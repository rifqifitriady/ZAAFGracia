import { expect, type Locator, type Page } from '@playwright/test';

interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** True when two boxes share any area (touching edges do not count). */
export function overlaps(a: Box, b: Box): boolean {
  return a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
}

/** True when `inner` lies inside `outer`, allowing half a pixel for rounding. */
export function inside(inner: Box, outer: Box): boolean {
  return (
    inner.x >= outer.x - 0.5 &&
    inner.y >= outer.y - 0.5 &&
    inner.x + inner.width <= outer.x + outer.width + 0.5 &&
    inner.y + inner.height <= outer.y + outer.height + 0.5
  );
}

async function box(locator: Locator): Promise<Box> {
  const found = await locator.boundingBox();
  expect(found, 'element has a layout box').not.toBeNull();
  return found!;
}

/**
 * The draft bar's checks (schema, Rust validation, save state) never slide under its actions:
 * neither the group nor any status inside it overlaps the "Draft actions" group, and nothing
 * overflows the group.
 */
export async function expectDraftBarClear(page: Page) {
  const checks = page.getByRole('group', { name: 'Draft checks' });
  const actions = await box(page.getByRole('group', { name: 'Draft actions' }));
  expect(overlaps(await box(checks), actions), 'checks overlap actions').toBe(false);
  for (const status of await checks.getByRole('status').all()) {
    expect(overlaps(await box(status), actions), 'a status overlaps actions').toBe(false);
  }
  expect(await checks.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
}

/** Every overview KPI card keeps its label and value inside its own box. */
export async function expectKpiCardsContainText(page: Page) {
  const cards = await page.getByRole('main').locator('dl').first().locator(':scope > div').all();
  expect(cards.length).toBe(5);
  for (const card of cards) {
    const outer = await box(card);
    for (const part of [card.locator('dt'), card.locator('dd')]) {
      expect(inside(await box(part), outer), `${await card.locator('dt').textContent()} fits its card`).toBe(true);
      expect(await part.evaluate((el) => el.scrollWidth <= el.clientWidth + 0.5)).toBe(true);
    }
  }
}

/** `--color-control-border` (#9485AF), the boundary every control needs for 3:1 against white. */
export const CONTROL_BORDER = 'rgb(148, 133, 175)';

export async function expectControlBorder(control: Locator) {
  const colours = await control.evaluate((el) => {
    const style = getComputedStyle(el);
    return [style.borderTopColor, style.borderRightColor, style.borderBottomColor, style.borderLeftColor];
  });
  expect(colours).toEqual([CONTROL_BORDER, CONTROL_BORDER, CONTROL_BORDER, CONTROL_BORDER]);
}
