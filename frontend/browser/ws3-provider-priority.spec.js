const { test, expect } = require('@playwright/test');
const { motionSettled, motionSettledIn } = require('./motion-settled');

/* WS3.1: a premium provider's Priority, on the real application.
 *
 * The control sits right-aligned on the Additional Settings row of every
 * premium card except Usenet, opens the topbar's composite number menu
 * (title above, [-] value [+] in one field, hint below), never toggles the
 * disclosure, and writes through the canonical integration configuration:
 * steps at once, typed entry where it ends (Enter or a press elsewhere), an
 * invalid entry refused with nothing sent. The value is the server's after a
 * reload. A server that publishes no priority is offered none. This file
 * leaves AllDebrid's priority at 0, as it found it. */

const PREMIUM = ['alldebrid', 'debridlink', 'premiumize', 'realdebrid', 'torbox'];

async function openServices(page) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.goto('/');
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await motionSettled(page, '#content');
  await page.locator('#view-settings [data-tab="sources"]:not(.dp-motion-still *)').click();
}

async function expand(card) {
  const disclosure = card.locator('.dp-settings-disclosure');
  if (await disclosure.getAttribute('aria-expanded') !== 'true') await disclosure.click();
  // Measured at rest, not while its configuration rolls down.
  await motionSettledIn(card);
}

async function stored(request) {
  const body = await (await request.get('/api/integrations/alldebrid/configuration')).json();
  return body.preference;
}

test.afterAll(async ({request}) => {
  await request.patch('/api/integrations/alldebrid/configuration', {data: {preference: 0}});
});

test('each premium card but Usenet has Priority on its Additional Settings row', async ({page}) => {
  await openServices(page);
  for (const identity of PREMIUM) {
    const card = page.locator(`.dp-settings-provider-card--${identity}`);
    await expand(card);
    const frame = card.locator('.dp-settings-additional-frame');
    await expect(frame.locator('[data-provider-priority-toggle]')).toBeVisible();
    const row = await frame.locator('.dp-settings-additional > summary').boundingBox();
    const button = await frame.locator('[data-provider-priority-toggle]').boundingBox();
    // Right-aligned on the summary's own row, clear of its label.
    expect(Math.abs((button.x + button.width) - (row.x + row.width))).toBeLessThanOrEqual(2);
    expect(Math.abs((button.y + button.height / 2) - (row.y + row.height / 2))).toBeLessThanOrEqual(2);
    const label = await frame.locator('.dp-settings-additional > summary > span').boundingBox();
    expect(label.x + label.width).toBeLessThan(button.x);
  }
  const usenet = page.locator('.dp-settings-provider-card--usenet');
  await expand(usenet);
  await expect(usenet.locator('.dp-provider-priority')).toHaveCount(0);
});

test('Priority opens the composite number menu and applies like the topbar control', async ({page, request}) => {
  expect(await stored(request)).toBe(0);                       // the default, never stored
  await openServices(page);
  const card = page.locator('.dp-settings-provider-card--alldebrid');
  await expand(card);
  const details = card.locator('details.dp-settings-additional');
  const wasOpen = await details.evaluate(node => node.open);
  const control = card.locator('.dp-provider-priority');
  const toggle = control.locator('[data-provider-priority-toggle]');
  const menu = control.locator('.dp-provider-priority-menu');
  const field = control.locator('[data-provider-priority-field]');
  const minus = control.locator('.runtime-cap-step[data-step="-1"]');
  const plus = control.locator('.runtime-cap-step[data-step="1"]');
  const patches = [];
  page.on('request', item => {
    if (item.method() === 'PATCH' && item.url().endsWith('/api/integrations/alldebrid/configuration')) {
      patches.push(item.postDataJSON());
    }
  });

  await toggle.click();
  await expect(menu).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  expect(await details.evaluate(node => node.open)).toBe(wasOpen);   // the disclosure did not move
  // The topbar's own structure: title centred above, the field with its
  // minus and plus inside its two ends, the hint below.
  const title = await menu.locator('.runtime-cap-title').boundingBox();
  const input = await field.boundingBox();
  const hint = await menu.locator('small').boundingBox();
  expect(title.y + title.height).toBeLessThanOrEqual(input.y);
  expect(hint.y).toBeGreaterThanOrEqual(input.y + input.height);
  expect(await menu.locator('.runtime-cap-title').evaluate(node => getComputedStyle(node).textAlign)).toBe('center');
  expect(await field.evaluate(node => getComputedStyle(node).textAlign)).toBe('center');
  for (const step of [minus, plus]) {
    const box = await step.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(input.x);
    expect(box.x + box.width).toBeLessThanOrEqual(input.x + input.width);
  }
  // Drawn, not clipped by its card: the field is what is under its own centre.
  expect(await field.evaluate(node => {
    const box = node.getBoundingClientRect();
    return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === node;
  })).toBe(true);
  await expect(field).toHaveValue('0');
  await expect(minus).toBeDisabled();
  await expect(plus).toBeEnabled();

  // A step applies at once.
  await plus.click();
  await expect(field).toHaveValue('1');
  await expect.poll(() => stored(request)).toBe(1);
  await field.press('ArrowUp');
  await expect.poll(() => stored(request)).toBe(2);

  // Typed entry applies where it ends: a press elsewhere (click-away).
  await field.fill('100');
  expect(await stored(request)).toBe(2);                       // nothing while typing
  await card.locator('.card-body').first().click({position: {x: 4, y: 4}});
  await expect.poll(() => stored(request)).toBe(100);
  await expect(menu).toBeHidden();
  await toggle.click();
  await expect(field).toHaveValue('100');
  await expect(plus).toBeDisabled();
  await expect(minus).toBeEnabled();

  // Invalid entries are refused here: a message, the saved value shown again, nothing sent.
  const sent = patches.length;
  for (const entry of ['101', '-1', '2.5', '', '1e2']) {
    await field.fill(entry);
    await field.press('Enter');
    await expect(page.locator('.toast').filter({hasText: 'Enter a whole number from 0 to 100. Nothing was saved.'}).first()).toBeVisible();
    await expect(field).toHaveValue('100');
  }
  expect(patches.length).toBe(sent);
  expect(await stored(request)).toBe(100);
  expect(patches.every(body => Object.keys(body).length === 1 && Number.isInteger(body.preference))).toBe(true);

  // Enter applies a valid entry.
  await field.fill('40');
  await field.press('Enter');
  await expect.poll(() => stored(request)).toBe(40);

  // The value is the server's after a reload.
  await page.reload();
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await motionSettled(page, '#content');
  await page.locator('#view-settings [data-tab="sources"]:not(.dp-motion-still *)').click();
  const again = page.locator('.dp-settings-provider-card--alldebrid');
  await expand(again);
  await again.locator('[data-provider-priority-toggle]').click();
  await expect(again.locator('[data-provider-priority-field]')).toHaveValue('40');
  await expect(again.locator('[data-provider-priority-toggle]')).toHaveAttribute('aria-label', 'Set AllDebrid priority (now 40)');
});

test('Escape and a press outside close the menu through the shared sheet lifetime', async ({page}) => {
  await openServices(page);
  const card = page.locator('.dp-settings-provider-card--alldebrid');
  await expand(card);
  const toggle = card.locator('[data-provider-priority-toggle]');
  const menu = card.locator('.dp-provider-priority-menu');
  await toggle.click();
  await expect(menu).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(menu).toBeHidden();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await toggle.click();
  await expect(menu).toBeVisible();
  await card.locator('.card-body').first().click({position: {x: 4, y: 4}});
  await expect(menu).toBeHidden();
});

test('a server that publishes no priority is offered none', async ({page}) => {
  await page.route('**/api/settings', async route => {
    const response = await route.fetch();
    const body = await response.json();
    for (const entry of Object.values(body.integrations || {})) delete entry.preference;
    await route.fulfill({response, json: body});
  });
  await openServices(page);
  const card = page.locator('.dp-settings-provider-card--alldebrid');
  await expand(card);
  await expect(card.locator('details.dp-settings-additional')).toBeAttached();
  await expect(page.locator('.dp-provider-priority')).toHaveCount(0);
});
