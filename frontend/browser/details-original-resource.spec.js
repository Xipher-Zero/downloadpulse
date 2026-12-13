const { test, expect } = require('@playwright/test');

/* DP 1.0.13 -- Details' Original Resource: the backend's complete safe URL on
 * hover or keyboard focus, and Copy URL in the application's one menu only when
 * the backend allows it, copying exactly that value. */

const LONG_PATH = Array(6).fill('a-deliberately-long-release-directory').join('/') + '/Release.Name.2026.part01.rar';
const FULL = `https://files.example/${LONG_PATH}`;
const COMPACT = FULL.slice(0, 117) + '…' + FULL.slice(-60);

const detail = (id, extra) => ({
  id, name: 'Release', status: 'downloading', progress: 40, size_bytes: 1024, source: 'direct_link',
  created_at: '2026-01-01T00:00:00Z', completed_at: null, hash: '', files: [], source_outcomes: [],
  events: [], executors: ['aria2'], route_attempts: [], execution_attempts: [],
  original_resource: COMPACT, original_resource_sanitized_full: FULL, original_resource_copy_allowed: true,
  ...extra,
});

async function boot(page, details, {clipboard = 'resolve'} = {}) {
  await page.addInitScript(mode => {
    window.__copied = [];
    window.__copyGate = null;
    const writeText = text => {
      if (mode === 'reject') return Promise.reject(new DOMException('Write permission denied.', 'NotAllowedError'));
      if (mode === 'defer') return new Promise(resolve => { window.__copyGate = () => { window.__copied.push(text); resolve(); }; });
      window.__copied.push(text);
      return Promise.resolve();
    };
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText}});
  }, clipboard);
  const byId = new Map(details.map(item => [String(item.id), item]));
  await page.route(url => /^\/api\/torrents\/\d+$/.test(url.pathname), route => {
    const item = byId.get(new URL(route.request().url()).pathname.split('/').pop());
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(item)});
  });
  await page.route(url => url.pathname === '/api/torrents',
    route => route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({items: details, total: details.length})}));
  await page.goto('/');
  return {set: item => byId.set(String(item.id), item)};
}
const open = async (page, id) => {
  await page.evaluate(value => showDetail(value), id);
  await expect(page.locator('#modal-body .detail-grid')).toBeVisible();
};
const field = page => page.locator('.dp-detail-original-resource .dv');
const value = page => page.locator('.dp-detail-resource');
// The one application tooltip (ui-tooltip.js) that presents the complete URL.
const tip = page => page.locator('#dp-tooltip');
const menu = page => page.locator('.dp-row-menu');
const box = locator => locator.evaluate(node => { const r = node.getBoundingClientRect(); return {x: r.left, y: r.top, width: r.width, height: r.height, right: r.right, bottom: r.bottom}; });

test('the compact row is one line and hover shows the complete safe URL, text only, inside the row', async ({page}) => {
  await boot(page, [detail(1), detail(2, {original_resource_sanitized_full: undefined, original_resource_copy_allowed: false})]);
  await open(page, 2);
  const plain = await box(page.locator('.dp-detail-original-resource'));
  await expect(field(page)).toHaveText(COMPACT);
  await expect(value(page)).toHaveCount(0);
  await expect(tip(page)).toBeHidden();

  await open(page, 1);
  await expect(value(page)).toHaveText(COMPACT);
  // T-2 (operator, 2026-12-12): with its chevron the row is one line, so never taller than the
  // wrapped plain value (no complete URL to expand), in the same column.
  const row = await box(page.locator('.dp-detail-original-resource'));
  expect(row.x).toBe(plain.x);
  expect(row.width).toBe(plain.width);
  expect(row.height).toBeLessThan(plain.height);
  await expect(tip(page)).toBeHidden();
  await value(page).hover();
  await expect(tip(page)).toBeVisible();
  await expect(tip(page)).toHaveText(FULL);
  expect(FULL.length).toBeGreaterThan(180);
  await expect(tip(page)).toHaveAttribute('role', 'tooltip');
  await expect(value(page)).toHaveAttribute('aria-describedby', 'dp-tooltip');
  await expect(value(page)).not.toHaveAttribute('title');               // no native popup beside it
  // Hovering opens no URL, and the row never moved.
  expect(page.url()).toMatch(/\/$/);
  expect(await box(page.locator('.dp-detail-original-resource'))).toEqual(row);
  // Beside the value it describes -- just above or below, overlapping it across, never over it -- and
  // inside the viewport.
  const at = await box(value(page));
  const shown = await box(tip(page));
  expect(shown.bottom <= at.y + 0.5 || shown.y >= at.bottom - 0.5).toBe(true);
  expect(Math.min(Math.abs(at.y - shown.bottom), Math.abs(shown.y - at.bottom))).toBeLessThanOrEqual(10);
  expect(shown.x).toBeLessThan(at.right);
  expect(shown.right).toBeGreaterThan(at.x);
  const viewport = page.viewportSize();
  expect(shown.x).toBeGreaterThanOrEqual(0);
  expect(shown.right).toBeLessThanOrEqual(viewport.width);
  expect(shown.bottom).toBeLessThanOrEqual(viewport.height);
  // Leaving hides it.
  await page.mouse.move(2, 2);
  await expect(tip(page)).toBeHidden();
});

test('keyboard focus shows it, Escape dismisses it without leaving or closing Details', async ({page}) => {
  await boot(page, [detail(3, {original_resource_copy_allowed: false})]);
  await open(page, 3);
  await page.keyboard.press('Shift');
  await value(page).focus();
  await expect(tip(page)).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(tip(page)).toBeHidden();
  await expect(value(page)).toBeFocused();
  await expect(page.locator('#overlay.open')).toHaveCount(1);
  await page.keyboard.press('Tab');
  await page.keyboard.press('Shift+Tab');
  await expect(value(page)).toBeFocused();
  await expect(tip(page)).toBeVisible();
});

for (const theme of ['dark', 'light']) {
  test(`a very long URL stays bounded and scrollable at a narrow viewport (${theme})`, async ({page}) => {
    const huge = 'https://files.example/' + Array(160).fill('segment-without-spaces').join('/') + '/file.bin';
    await page.setViewportSize({width: 390, height: 760});
    await boot(page, [detail(4, {original_resource: huge.slice(0, 117) + '…' + huge.slice(-60), original_resource_sanitized_full: huge})]);
    await page.evaluate(mode => { document.body.classList.toggle('light', mode === 'light'); }, theme);
    await open(page, 4);
    await value(page).hover();
    await expect(tip(page)).toBeVisible();
    const shown = await box(tip(page));
    expect(shown.x).toBeGreaterThanOrEqual(0);
    expect(shown.right).toBeLessThanOrEqual(390);
    expect(shown.bottom).toBeLessThanOrEqual(760);
    const scroll = await tip(page).evaluate(node => ({scroll: node.scrollHeight, client: node.clientHeight, text: node.textContent}));
    expect(scroll.text).toBe(huge);
    expect(scroll.scroll).toBeGreaterThan(scroll.client);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    // The pointer can reach the tooltip and scroll it.
    await tip(page).hover();
    await page.mouse.wheel(0, 200);
    await expect.poll(() => tip(page).evaluate(node => node.scrollTop)).toBeGreaterThan(0);
    await expect(tip(page)).toBeVisible();
    await page.screenshot({path: test.info().outputPath(`long-hover-${theme}.png`)});
  });
}

test('the pointer moves continuously from the value across the gap into the long URL, scrolls it, and leaving the region dismisses it', async ({page}) => {
  const huge = 'https://files.example/' + Array(160).fill('segment-without-spaces').join('/') + '/file.bin';
  await boot(page, [detail(8, {original_resource: huge.slice(0, 117) + '…' + huge.slice(-60), original_resource_sanitized_full: huge})]);
  await open(page, 8);
  const v = await box(value(page));
  const start = {x: v.x + Math.min(40, v.width / 2), y: v.y + v.height / 2};
  await page.mouse.move(start.x, start.y);
  await expect(tip(page)).toBeVisible();
  const t = await box(tip(page));
  expect(Math.min(Math.abs(t.y - v.bottom), Math.abs(v.y - t.bottom))).toBeGreaterThanOrEqual(6);   // there is a gap to cross
  // A straight path, pixel by pixel, from the value into the tooltip -- through the gap.
  const end = {x: Math.min(Math.max(start.x, t.x + 20), t.right - 20), y: t.y < v.y ? t.bottom - 20 : t.y + 20};
  const steps = Math.ceil(Math.abs(end.y - start.y));
  for (let i = 1; i <= steps; i += 1) {
    await page.mouse.move(start.x + (end.x - start.x) * i / steps, start.y + (end.y - start.y) * i / steps);
    expect(await tip(page).isVisible(), `step ${i} of ${steps}`).toBe(true);
  }
  await page.mouse.wheel(0, 200);
  await expect.poll(() => tip(page).evaluate(node => node.scrollTop)).toBeGreaterThan(0);
  await expect(tip(page)).toBeVisible();
  // Back again the same way: still shown on the value.
  for (let i = steps - 1; i >= 0; i -= 1) await page.mouse.move(start.x + (end.x - start.x) * i / steps, start.y + (end.y - start.y) * i / steps);
  await expect(tip(page)).toBeVisible();
  // Leaving the value sideways, outside the value, the tooltip and the way between them, dismisses it.
  const side = Math.max(v.x - 30, 1);
  for (let x = start.x; x >= side; x -= 4) await page.mouse.move(x, start.y);
  await expect(tip(page)).toBeHidden();
});

test('an allowed URL offers Copy URL in the DP menu and copies exactly the approved value, after success', async ({page}) => {
  await boot(page, [detail(5)], {clipboard: 'defer'});
  await open(page, 5);
  await value(page).click({button: 'right'});
  await expect(menu(page)).toHaveCount(1);
  await expect(menu(page)).toHaveAttribute('role', 'menu');
  await expect(menu(page).locator('[role="menuitem"]')).toHaveText(['Copy URL']);
  await expect(menu(page).locator('[role="menuitem"]')).toBeFocused();
  // Inside the dialog, above it, and the tooltip steps aside for the menu.
  expect(await menu(page).evaluate(node => node.parentElement.id)).toBe('overlay');
  await expect(tip(page)).toBeHidden();
  const at = await box(menu(page));
  expect(await page.evaluate(([x, y]) => !!document.elementFromPoint(x, y)?.closest('.dp-row-menu'), [at.x + 8, at.y + 8])).toBe(true);
  for (const theme of ['dark', 'light']) {
    await page.evaluate(mode => document.body.classList.toggle('light', mode === 'light'), theme);
    await page.screenshot({path: test.info().outputPath(`copy-menu-${theme}.png`)});
  }
  await page.locator('.dp-row-menu [role="menuitem"]').click();
  await expect(menu(page)).toHaveCount(0);
  // Pending: nothing claimed yet.
  await page.waitForTimeout(150);
  await expect(page.locator('.toast', {hasText: 'URL copied'})).toHaveCount(0);
  await page.evaluate(() => window.__copyGate());
  await expect(page.locator('.toast', {hasText: 'URL copied'})).toHaveCount(1);
  expect(await page.evaluate(() => window.__copied)).toEqual([FULL]);
  await expect(value(page)).toBeFocused();
  expect(page.url()).toMatch(/\/$/);
});

test('a rejected clipboard write reports failure and never success', async ({page}) => {
  await boot(page, [detail(6)], {clipboard: 'reject'});
  await open(page, 6);
  await value(page).click({button: 'right'});
  await page.locator('.dp-row-menu [role="menuitem"]').click();
  await expect(page.locator('.toast', {hasText: 'Could not copy the URL'})).toHaveCount(1);
  await expect(page.locator('.toast', {hasText: 'URL copied'})).toHaveCount(0);
});

test('a sanitized or unproven resource offers no Copy URL and keeps its safe text only', async ({page}) => {
  const redacted = 'https://files.example/a.bin?…';
  await boot(page, [
    detail(7, {original_resource: redacted, original_resource_sanitized_full: redacted, original_resource_copy_allowed: false}),
    detail(8, {original_resource_copy_allowed: 'true'}),
    detail(9, {original_resource_sanitized_full: undefined}),
  ]);
  for (const id of [7, 8, 9]) {
    await open(page, id);
    const target = id === 9 ? field(page) : value(page);
    await target.click({button: 'right'});
    await expect(menu(page)).toHaveCount(0);
  }
  await open(page, 7);
  await value(page).hover();
  await expect(tip(page)).toHaveText(redacted);
  expect(await page.evaluate(() => window.__copied)).toEqual([]);
  await page.screenshot({path: test.info().outputPath('ineligible-hover-dark.png')});
});

test('selection change, refresh, closing and navigation retire the menu and what it would copy', async ({page}) => {
  const other = 'https://other.example/second.bin';
  const fixture = await boot(page, [detail(10), detail(11, {original_resource: other, original_resource_sanitized_full: other})]);
  // Another transfer's Details.
  await open(page, 10);
  await value(page).click({button: 'right'});
  await expect(menu(page)).toHaveCount(1);
  await open(page, 11);
  await expect(menu(page)).toHaveCount(0);
  await value(page).click({button: 'right'});
  await page.locator('.dp-row-menu [role="menuitem"]').click();
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([other]);
  // A refresh of the same transfer that withdraws Copy URL.
  await open(page, 10);
  await value(page).click({button: 'right'});
  await expect(menu(page)).toHaveCount(1);
  fixture.set(detail(10, {original_resource_copy_allowed: false}));
  await open(page, 10);
  await expect(menu(page)).toHaveCount(0);
  await value(page).click({button: 'right'});
  await expect(menu(page)).toHaveCount(0);
  fixture.set(detail(10));
  // Closing Details and navigating close it.
  await open(page, 10);
  await value(page).click({button: 'right'});
  await page.evaluate(() => window.DPModal.requestModalClose('close'));
  await expect(menu(page)).toHaveCount(0);
  await open(page, 10);
  await value(page).click({button: 'right'});
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:navigation')));
  await expect(menu(page)).toHaveCount(0);
  expect(await page.evaluate(() => window.__copied)).toEqual([other]);
});

test('keyboard: Shift+F10 and the Context Menu key open it at the value; Enter copies; Escape returns focus', async ({page}) => {
  await boot(page, [detail(12)]);
  await open(page, 12);
  for (const key of ['Shift+F10', 'ContextMenu']) {
    await value(page).focus();
    await page.keyboard.press(key);
    await expect(menu(page)).toBeVisible();
    await expect(menu(page).locator('[role="menuitem"]')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(menu(page)).toHaveCount(0);
    await expect(value(page)).toBeFocused();
    await expect(page.locator('#overlay.open')).toHaveCount(1);
  }
  await page.keyboard.press('Shift+F10');
  await page.keyboard.press('Enter');
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([FULL]);
  await expect(value(page)).toBeFocused();
});

test('a hostile-looking safe value is text, never markup, and nothing navigates', async ({page}) => {
  const hostile = 'https://files.example/"><img src=x onerror="window.__pwned=1">&amp;<script>window.__pwned=2</script>';
  await boot(page, [detail(13, {original_resource: hostile, original_resource_sanitized_full: hostile})]);
  await open(page, 13);
  await value(page).hover();
  await expect(tip(page)).toHaveText(hostile);
  await expect(value(page)).toHaveText(hostile);
  await expect(page.locator('#modal-body img, #modal-body script')).toHaveCount(0);
  await value(page).click();
  await value(page).click({button: 'right'});
  await page.locator('.dp-row-menu [role="menuitem"]').click();
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([hostile]);
  expect(await page.evaluate(() => window.__pwned)).toBeUndefined();
  expect(page.url()).toMatch(/\/$/);
});

// ── E03 (1.0.15): Copy URL, visible beside the value it copies ──
const copyButton = page => page.locator('.dp-detail-original-resource .dp-detail-resource-copy');
// A capture of the settled page: Details' own entrance and the disclosure's motion finished.
const settled = page => page.waitForFunction(() => document.getAnimations().every(motion => motion.playState !== 'running'));
const toggle = page => page.locator('.dp-detail-original-resource .dp-detail-resource-toggle');
const expanded = page => page.locator('.dp-detail-original-resource .dp-detail-resource-expanded');
const expandedUrl = page => expanded(page).locator('.dp-detail-resource-expanded-url');
const said = (page, key, values) => page.evaluate(([k, v]) => window.DPI18n.t(k, v), [key, values]);
const toggleName = async (page, open) => said(page, open ? 'settings.disclosure.collapse' : 'settings.disclosure.expand',
  {subject: await said(page, 'details.field.original_resource', {})});
// Details never scrolls sideways and the row never grows past its cell.
const contained = page => page.evaluate(() => {
  const body = document.getElementById('modal-body');
  const cell = document.querySelector('.dp-detail-original-resource').getBoundingClientRect();
  const inner = [...document.querySelectorAll('.dp-detail-original-resource *')].filter(node => node.getClientRects().length);
  return body.scrollWidth <= body.clientWidth + 1
    && inner.every(node => { const r = node.getBoundingClientRect(); return r.left >= cell.left - 1 && r.right <= cell.right + 1; });
});
// The chevron follows the compact value's last line, in the reading direction.
const follows = page => page.evaluate(() => {
  const rects = document.querySelector('.dp-detail-resource').getClientRects();
  const last = rects[rects.length - 1];
  const b = document.querySelector('.dp-detail-resource-toggle').getBoundingClientRect();
  const rtl = document.documentElement.dir === 'rtl';
  const beside = rtl ? b.right <= last.left + 1 : b.left >= last.right - 1;
  const onLine = b.top < last.bottom && b.bottom > last.top;
  return beside && onLine;
});

test('collapsed by default: the compact value with DP\'s chevron right after it, and nothing else', async ({page}) => {
  await boot(page, [detail(14)]);
  await open(page, 14);
  await expect(value(page)).toHaveText(COMPACT);
  await expect(toggle(page)).toHaveCount(1);
  await expect(toggle(page)).toHaveAttribute('type', 'button');
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(toggle(page)).toHaveAttribute('aria-controls', 'dp-detail-resource-expanded');
  await expect(toggle(page)).toHaveAccessibleName('Expand Original Resource');
  await expect(toggle(page)).toHaveAttribute('data-tooltip', 'Expand Original Resource');
  await expect(toggle(page).locator('svg[data-dp-lucide="chevronRight"]')).toHaveCount(1);
  expect(await follows(page)).toBe(true);
  // One line (operator, 2026-12-12, T-2): truncated with an ellipsis, never wrapped.
  const line = await value(page).evaluate(node => ({lines: node.getClientRects().length,
    truncated: node.scrollWidth > node.clientWidth, ellipsis: getComputedStyle(node).textOverflow,
    height: node.getBoundingClientRect().height, lineHeight: parseFloat(getComputedStyle(node).lineHeight) || 20}));
  expect(line).toMatchObject({lines: 1, truncated: true, ellipsis: 'ellipsis'});
  expect(line.height).toBeLessThan(line.lineHeight * 1.5);
  // No complete URL and no visible Copy URL until the operator expands it.
  await expect(expanded(page)).toBeHidden();
  await expect(copyButton(page)).toBeHidden();
  expect(await contained(page)).toBe(true);
  await settled(page);
  await page.screenshot({path: test.info().outputPath('resource-collapsed-desktop.png')});
});

test('expanding shows the complete URL beneath the row with Copy URL beside it; collapsing removes both', async ({page}) => {
  await boot(page, [detail(14)]);
  await open(page, 14);
  // Its size (Details is centred, so the whole dialog may move as it grows).
  const size = async () => { const b = await box(field(page)); return {width: b.width, height: b.height}; };
  const row = await size();
  // From the keyboard: the chevron is a button in the tab order.
  await toggle(page).focus();
  await page.keyboard.press('Enter');
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'true');
  await expect(toggle(page)).toHaveAccessibleName('Collapse Original Resource');
  await expect(expanded(page)).toBeVisible();
  await expect(expandedUrl(page)).toHaveText(FULL);
  // The compact value stays as it was; the complete URL is beneath the row.
  await expect(value(page)).toHaveText(COMPACT);
  expect(await size()).toEqual(row);
  const region = await box(expanded(page));
  expect(region.y).toBeGreaterThanOrEqual((await box(field(page))).bottom - 0.5);
  // Copy URL beside the complete URL, after it in the reading direction.
  await expect(copyButton(page)).toBeVisible();
  await expect(copyButton(page)).toHaveAccessibleName('Copy URL');
  await expect(copyButton(page)).toHaveAttribute('data-tooltip', 'Copy URL');
  await expect(copyButton(page).locator('svg[data-dp-lucide="copy"]')).toHaveCount(1);
  const u = await box(expandedUrl(page)), b = await box(copyButton(page));
  expect(b.x).toBeGreaterThanOrEqual(u.right - 1);
  expect(await contained(page)).toBe(true);
  await settled(page);
  await page.screenshot({path: test.info().outputPath('resource-expanded-desktop.png')});
  await copyButton(page).click();
  await expect(page.locator('.toast', {hasText: 'URL copied'})).toHaveCount(1);
  expect(await page.evaluate(() => window.__copied)).toEqual([FULL]);
  // The value keeps its tooltip and its own Copy URL menu while expanded.
  await value(page).hover();
  await expect(tip(page)).toHaveText(FULL);
  await value(page).click({button: 'right'});
  await expect(menu(page).locator('[role="menuitem"]')).toHaveText(['Copy URL']);
  await page.keyboard.press('Escape');
  await expect(menu(page)).toHaveCount(0);
  // Collapsing removes the complete URL and the visible button; focus stays on the chevron.
  await toggle(page).focus();
  await page.keyboard.press('Space');
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(expanded(page)).toBeHidden();
  await expect(copyButton(page)).toBeHidden();
  await expect(toggle(page)).toBeFocused();
  expect(await size()).toEqual(row);
});

test('the Copy URL button reports a rejected write, and none is offered where copying is not allowed', async ({page}) => {
  await boot(page, [
    detail(15),
    detail(16, {original_resource: 'https://files.example/a.bin?…', original_resource_sanitized_full: 'https://files.example/a.bin?…',
                original_resource_copy_allowed: false}),
    detail(17, {original_resource_copy_allowed: 'true'}),
    detail(18, {original_resource_sanitized_full: undefined}),
  ], {clipboard: 'reject'});
  await open(page, 15);
  await toggle(page).click();
  await copyButton(page).click();
  await expect(page.locator('.toast', {hasText: 'Could not copy the URL'})).toHaveCount(1);
  await expect(page.locator('.toast', {hasText: 'URL copied'})).toHaveCount(0);
  // A sanitized or unproven URL still expands to its complete safe text, with no Copy URL.
  for (const id of [16, 17]) {
    await open(page, id);
    await toggle(page).click();
    await expect(expanded(page)).toBeVisible();
    await expect(copyButton(page)).toHaveCount(0);
  }
  await expect(expandedUrl(page)).toHaveText(FULL);
  // Without a complete safe URL there is nothing to expand.
  await open(page, 18);
  await expect(toggle(page)).toHaveCount(0);
  await expect(copyButton(page)).toHaveCount(0);
});

test('a Copy URL button from Details that have since changed copies nothing', async ({page}) => {
  const other = 'https://other.example/second.bin';
  await boot(page, [detail(19), detail(20, {original_resource: other, original_resource_sanitized_full: other})]);
  await open(page, 19);
  await toggle(page).click();
  // Hold the button of transfer 19's Details, then show transfer 20's.
  await copyButton(page).evaluate(node => { window.__stale = node; });
  await open(page, 20);
  await page.evaluate(() => window.__stale.click());
  await expect(page.locator('.toast', {hasText: 'Details changed. Nothing was copied.'})).toHaveCount(1);
  expect(await page.evaluate(() => window.__copied)).toEqual([]);
  // Transfer 20's own button copies its own URL.
  await toggle(page).click();
  await copyButton(page).click();
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([other]);
});

test('a refresh of the same transfer keeps the operator\'s choice; another transfer or a reopened Details starts collapsed', async ({page}) => {
  const fixture = await boot(page, [detail(23), detail(24)]);
  await open(page, 23);
  await toggle(page).click();
  await expect(expanded(page)).toBeVisible();
  // The live refresh (a changed answer for the same transfer), and a repeated opening of it.
  fixture.set(detail(23, {progress: 55}));
  await page.evaluate(() => window.dpRefreshDetail());
  await expect(page.locator('#modal-body .dp-detail-progress .dv')).toContainText('55');
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'true');
  await expect(expanded(page)).toBeVisible();
  // Copy URL still copies through the refreshed Details.
  await copyButton(page).click();
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([FULL]);
  await expect(page.locator('.toast', {hasText: 'Details changed'})).toHaveCount(0);
  await open(page, 23);
  await expect(expanded(page)).toBeVisible();
  // Another transfer's Details: collapsed.
  await open(page, 24);
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(expanded(page)).toBeHidden();
  // Back to the first one, and a closed then reopened Details: collapsed too.
  await open(page, 23);
  await expect(expanded(page)).toBeHidden();
  await toggle(page).click();
  await page.evaluate(() => window.DPModal.requestModalClose('close'));
  await open(page, 23);
  await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
  await expect(expanded(page)).toBeHidden();
});

for (const [label, viewport, locale] of [['handheld 390px', {width: 390, height: 780}, 'en'], ['320px', {width: 320, height: 640}, 'en'],
                                         ['320px RTL', {width: 320, height: 640}, 'ar']]) {
  test(`at ${label} the complete URL wraps inside Details and Copy URL is never pushed out`, async ({page}) => {
    await page.setViewportSize(viewport);
    await boot(page, [detail(21)]);
    if (locale !== 'en') await page.evaluate(code => window.DPI18n.setLocale(code, {catalog: `/i18n/${code}.js`, dir: 'rtl'}), locale);
    await open(page, 21);
    expect(await follows(page)).toBe(true);
    expect(await contained(page)).toBe(true);
    const name = label.replace(/\s+/g, '-');
    await settled(page);
  await page.screenshot({path: test.info().outputPath(`resource-collapsed-${name}.png`)});
    await toggle(page).click();
    await expect(expanded(page)).toBeVisible();
    // Wrapped across lines, inside the row; Details never scrolls sideways.
    const u = await box(expandedUrl(page));
    const lineHeight = await expandedUrl(page).evaluate(node => parseFloat(getComputedStyle(node).lineHeight));
    expect(u.height).toBeGreaterThan(lineHeight * 1.5);
    expect(await contained(page)).toBe(true);
    const b = await box(copyButton(page));
    if (locale === 'ar') expect(b.right).toBeLessThanOrEqual(u.x + 1);
    else expect(b.x).toBeGreaterThanOrEqual(u.right - 1);
    await expect(copyButton(page)).toHaveAccessibleName(await said(page, 'details.resource.copy', {}));
    await settled(page);
  await page.screenshot({path: test.info().outputPath(`resource-expanded-${name}.png`)});
  });
}

test('a live language change with Details open relabels the chevron and Copy URL and keeps their reading order', async ({page}) => {
  await boot(page, [detail(22)]);
  await open(page, 22);
  await toggle(page).click();
  await expect(toggle(page)).toHaveAccessibleName('Collapse Original Resource');
  for (const [code, dir] of [['en-XA', 'ltr'], ['ar', 'rtl']]) {
    await page.evaluate(([c, d]) => window.DPI18n.setLocale(c, d === 'rtl' ? {catalog: `/i18n/${c}.js`, dir: d} : {}), [code, dir]);
    const words = await toggleName(page, true);
    expect(words).not.toBe('Collapse Original Resource');
    await expect(toggle(page)).toHaveAccessibleName(words);
    await expect(toggle(page)).toHaveAttribute('data-tooltip', words);
    const copyWords = await said(page, 'details.resource.copy', {});
    await expect(copyButton(page)).toHaveAccessibleName(copyWords);
    expect(await follows(page)).toBe(true);
    const u = await box(expandedUrl(page)), b = await box(copyButton(page));
    if (dir === 'rtl') expect(b.right).toBeLessThanOrEqual(u.x + 1);
    else expect(b.x).toBeGreaterThanOrEqual(u.right - 1);
    await settled(page);
  await page.screenshot({path: test.info().outputPath(`resource-live-${code}.png`)});
  }
  // Collapsing in the new language says its own words; the copied value never changes.
  await copyButton(page).click();
  expect(await page.evaluate(() => window.__copied)).toEqual([FULL]);
  await toggle(page).click();
  await expect(toggle(page)).toHaveAccessibleName(await toggleName(page, false));
});

test('a trimmed safe URL offers Copy URL and copies its working link, never the redaction mark (T-2)', async ({page}) => {
  const watch = 'https://www.youtube.com/watch?v=Fixture_0-a';
  await boot(page, [detail(30, {original_resource: `${watch}&…`, original_resource_sanitized_full: `${watch}&…`,
    original_resource_copy_allowed: true, original_resource_copy_value: watch})]);
  await open(page, 30);
  await toggle(page).click();
  await expect(expandedUrl(page)).toHaveText(`${watch}&…`);
  await copyButton(page).click();
  await expect.poll(() => page.evaluate(() => window.__copied)).toEqual([watch]);
});
