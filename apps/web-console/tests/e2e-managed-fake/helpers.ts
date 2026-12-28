import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page, type TestInfo } from '@playwright/test';
import { mkdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

export const CONTROL = 'http://127.0.0.1:8196';
export const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
export const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";
export const PAYMENTS = '11111111-1111-4111-8111-111111111111';
export const ROLLOUT = '33333333-3333-4333-8333-333333333333';
export const SHA = 'ab'.repeat(32);
/** The host the example configuration's first route answers for: what a test types over to make an edit. */
export const EXAMPLE_HOST = 'api.localhost';

/**
 * Where the evidence screenshots go when ZAAF_E2E_EVIDENCE=1: docs/evidence/console-u3-managed/screenshots/<width>/<name>.png
 * (D22). Without it the screenshots go to the output directory of the test (test-results/managed-fake), so an ordinary run
 * never rewrites the committed files.
 */
const EVIDENCE = join(process.cwd(), '..', '..', 'docs', 'evidence', 'console-u3-managed', 'screenshots');

async function post(path: string, body: unknown = {}) {
  const response = await fetch(`${CONTROL}${path}`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`stack control ${path} answered ${response.status}`);
}

export const stack = {
  reset: () => post('/reset'),
  /** Replaces these keys of the fake control plane's data. */
  state: (keys: Record<string, unknown>) => post('/state', keys),
  idp: (settings: { login_as?: string | null; deny?: string | null; available?: boolean; fail_refresh?: boolean; auth_time_offset?: number }) => post('/idp', settings),
  controlPlane: (up: boolean) => post('/cp', { up }),
  /**
   * Puts the fake control plane in a named state: `editing` (real documents, a draft equal to generation 5), one step of the fleet,
   * another person's save, publish, halt, force promote or policy edit, an open canary rollout, or the canary node refusing it (`nack`).
   */
  scenario: (
    name: 'editing' | 'advance' | 'other_saves' | 'other_publishes' | 'open_rollout' | 'nack' | 'other_halts' | 'other_promotes' | 'other_policy',
    set = 'payments',
  ) => post('/scenario', { name, set }),
  /** One-shot faults of writes (see the fake stack's docstring). */
  faults: (list: Record<string, unknown>[]) => post('/state', { write_faults: list }),
  /** The writes the fake control plane has received, oldest first (documents are reduced to their hash). */
  calls: async (): Promise<
    {
      method: string;
      path: string;
      subject: string;
      if_match: string | null;
      draft_version: number | null;
      generation: number | null;
      reset_draft: boolean | null;
      mode: string | null;
      sha: string | null;
      status: number | null;
    }[]
  > => {
    const response = await fetch(`${CONTROL}/calls`);
    if (!response.ok) throw new Error(`stack control /calls answered ${response.status}`);
    return (await response.json()) as never;
  },
  /** The id, version and state of the newest rollout of a set (stack control `GET /rollout`). */
  rollout: async (set = 'payments'): Promise<{ id: string; version: number; state: string }> => {
    const response = await fetch(`${CONTROL}/rollout?set=${set}`);
    if (!response.ok) throw new Error(`stack control /rollout answered ${response.status}`);
    return (await response.json()) as never;
  },
  /** The `prompt` and `max_age` of each sign-in request the identity provider received, oldest first. */
  idpQueries: async (): Promise<{ prompt?: string; max_age?: string }[]> => {
    const response = await fetch(`${CONTROL}/idp/queries`);
    if (!response.ok) throw new Error(`stack control /idp/queries answered ${response.status}`);
    return (await response.json()) as never;
  },
};

/** Signs in as `user` through the fake identity provider and lands on `path`. */
export async function signIn(page: Page, user: string, path = '/') {
  await stack.idp({ login_as: user });
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

/** Below 1200 px the navigation is a drawer: opens it. At the wider widths it is always there. */
export async function openNavigation(page: Page) {
  if (await page.getByRole('dialog', { name: 'Main navigation' }).isVisible()) return;
  const toggle = page.getByRole('button', { name: 'Open navigation' });
  if (await toggle.isVisible()) await toggle.click();
}

/** Collects Content-Security-Policy violations and uncaught exceptions of the page for the whole test. */
export async function watchCsp(page: Page) {
  const violations: string[] = [];
  page.on('console', (message) => {
    if (/content security policy/i.test(message.text())) violations.push(message.text());
  });
  // An exception nobody caught (a page that crashed under the policy, say) fails the test as well.
  page.on('pageerror', (error) => violations.push(`Uncaught exception: ${error.message}`));
  await page.addInitScript(() => {
    document.addEventListener('securitypolicyviolation', (event) => console.error(`Content Security Policy violation: ${event.violatedDirective} ${event.blockedURI}`));
  });
  return violations;
}

/**
 * The page-level checks every state gets: axe (WCAG 2.2 AA), no horizontal page scroll, and a screenshot: the
 * evidence file under the width of the project that is running when ZAAF_E2E_EVIDENCE=1, else a file in the
 * output directory of the test.
 */
export async function checkPage(page: Page, name: string, testInfo: TestInfo) {
  await checkAccessible(page);
  await page.screenshot({ path: screenshotPath(name, testInfo), fullPage: true });
}

/** Where one screenshot goes: the committed evidence folder only when ZAAF_E2E_EVIDENCE=1. */
export function screenshotPath(name: string, testInfo: TestInfo): string {
  if (process.env.ZAAF_E2E_EVIDENCE !== '1') return testInfo.outputPath(`${name}.png`);
  const directory = join(EVIDENCE, testInfo.project.name);
  mkdirSync(directory, { recursive: true });
  return join(directory, `${name}.png`);
}

/** The same checks without a screenshot: axe (WCAG 2.2 AA) and no horizontal page scroll. */
export async function checkAccessible(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations, JSON.stringify(results.violations.map((v) => ({ id: v.id, nodes: v.nodes.map((n) => n.target) })))).toEqual([]);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  const wide = overflow <= 1 ? [] : await page.evaluate(() => {
    const out: string[] = [];
    for (const element of document.body.querySelectorAll('*')) {
      const box = element.getBoundingClientRect();
      let clipped = false;
      for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        if (getComputedStyle(parent).overflowX !== 'visible' && getComputedStyle(element).position !== 'absolute') clipped = true;
      }
      if (!clipped && box.right > window.innerWidth + 1) out.push(`${element.tagName.toLowerCase()}.${String(element.className).slice(0, 40)} right=${Math.round(box.right)}`);
    }
    return out.slice(0, 8);
  });
  expect(overflow, `the page scrolls horizontally: ${wide.join(' | ')}`).toBeLessThanOrEqual(1);
}

/** The example configuration the fake serves as generation 5 and as the draft (examples/standalone/gateway.json). */
export function readExample(): { spec: { routes: { id: string; hostnames: string[] }[] } } & Record<string, unknown> {
  return JSON.parse(readFileSync(join(process.cwd(), '..', '..', 'examples', 'standalone', 'gateway.json'), 'utf8')) as never;
}

export const node = (id: string, over: Record<string, unknown> = {}) => ({
  node_id: id,
  description: null,
  canary: false,
  cohort: false,
  connected: true,
  connected_at: '2026-12-16T10:00:00Z',
  last_seen_at: '2026-12-16T11:59:30Z',
  runtime_version: '1.0.0',
  capabilities: ['managed_staleness'],
  compatibility: 'compatible',
  missing_capabilities: [],
  certificate: { serial: '01', not_after: '2099-12-16T00:00:00Z' },
  active: { epoch: 1, generation: 5, content_sha256: SHA },
  desired: { epoch: 1, generation: 5, content_sha256: SHA },
  converged: true,
  stale_after: null,
  last_result: { status: 'ack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [] },
  ...over,
});

type Active = { epoch: number; generation: number } | null;

/** The summary the control plane computes over a node list: counts, and how many nodes run each revision. */
function summaryOf(items: Record<string, unknown>[]) {
  const generations = new Map<string, { epoch: number | null; generation: number | null; nodes: number }>();
  for (const item of items) {
    const active = item.active as Active;
    const key = `${active?.epoch}/${active?.generation}`;
    const entry = generations.get(key) ?? { epoch: active?.epoch ?? null, generation: active?.generation ?? null, nodes: 0 };
    entry.nodes += 1;
    generations.set(key, entry);
  }
  return {
    registered: items.length,
    connected: items.filter((n) => n.connected).length,
    converged: items.filter((n) => n.converged).length,
    nacked: items.filter((n) => (n.last_result as { status?: string } | null)?.status === 'nack').length,
    cohort: items.filter((n) => n.cohort).length,
    generations: [...generations.values()],
  };
}

export const nodes = (items: Record<string, unknown>[], summary: Record<string, unknown> = {}, rollout: unknown = null) => ({
  desired: { set_id: PAYMENTS, epoch: 1, generation: 5, content_sha256: SHA },
  rollout,
  summary: { ...summaryOf(items), ...summary },
  items,
  next_after: null,
});

export const rolloutRow = (over: Record<string, unknown> = {}) => ({
  id: ROLLOUT,
  state: 'promoted',
  mode: 'canary',
  target_generation: 5,
  baseline_generation: 4,
  cohort_size: 1,
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_at: '2026-12-16T09:30:00Z',
  ended_at: null,
  ...over,
});

export const rolloutDetail = (over: Record<string, unknown> = {}) => ({
  id: ROLLOUT,
  set_id: PAYMENTS,
  state: 'promoted',
  mode: 'canary',
  version: 4,
  target: { generation: 5, content_sha256: SHA, kind: 'publish', rollback_of: null },
  baseline: { generation: 4, content_sha256: 'cd'.repeat(32) },
  soak_seconds: 600,
  gate_since: '2026-12-16T09:10:00Z',
  promote_after: '2026-12-16T09:20:00Z',
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_by: 'system:distributor',
  promoted_at: '2026-12-16T09:30:00Z',
  halted_by: null,
  ended_at: null,
  halt_reason: [],
  cohort: [],
  counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 },
  ...over,
});

/** The fake control plane's answers for one fleet scenario of the derived fleet state (spec section 10). */
export function fleetScenario(rollout: Record<string, unknown> | null, detail: Record<string, unknown> | null, nodeResponse: unknown) {
  return {
    rollouts: { [PAYMENTS]: rollout ? [rollout] : [] },
    rollout_detail: detail ? { [ROLLOUT]: detail } : {},
    nodes: { [PAYMENTS]: nodeResponse },
  };
}

/** `test` with two automatic steps: every test starts from the default data, and ends with no CSP violation. */
export const test = base.extend<{ cleanStart: void }>({
  cleanStart: [
    async ({ page }, use) => {
      await stack.reset();
      // No colour transitions: axe and the screenshots must not catch a tab half-way between two colours.
      await page.emulateMedia({ reducedMotion: 'reduce' });
      const violations = await watchCsp(page);
      await use();
      expect(violations, 'Content Security Policy violations or uncaught exceptions').toEqual([]);
    },
    { auto: true },
  ],
});
