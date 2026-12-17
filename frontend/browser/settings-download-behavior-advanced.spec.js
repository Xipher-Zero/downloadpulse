const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');
const { settingsAtRest } = require('./settings-at-rest');

/* DP 1.0.13 Downloads -> Download Behavior & Limits -> Advanced Settings.
 *
 * The one owning spec FILE for the four transfer_policy keys it touches
 * (material_checkpoint_interval_seconds, graceful_stop_timeout_seconds,
 * private_lan_connections, skip_private_lan_confirmation). Each case sets the
 * state it needs itself, and the file returns every key to its documented
 * default through the canonical scoped surface -- never by replaying a stale
 * snapshot.
 */

const DEFAULTS = {
  material_checkpoint_interval_seconds: 5, graceful_stop_timeout_seconds: 10,
  private_lan_connections: false, skip_private_lan_confirmation: false,
};

async function resetPolicy(page) {
  const response = await page.request.patch('/api/transfer-policy', {data: DEFAULTS});
  expect(response.ok()).toBe(true);
}

async function openDownloads(page) {
  await page.goto('/');
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await expect(page.locator('#view-settings')).toHaveClass(/\bactive\b/);
  await motionSettled(page, '#content');
  await page.locator('#view-settings [data-tab="downloads"]:not(.dp-motion-still *)').click();
  await expect(page.locator('.dp-settings-panel[data-panel="downloads"]')).toBeVisible();
  // No disclosure press lands while the tab's slide is in flight (the
  // br-services-batch2 mechanism: a press lost to the moving deck).
  await settingsAtRest(page);
}

const card = page => page.locator('.dp-settings-download-engine-card');
const section = page => card(page).locator('.dp-settings-subsection', {hasText: 'Advanced Settings'});

test.afterAll(async ({browser}) => {
  const page = await browser.newPage();
  await resetPolicy(page);
  await page.close();
});

test('Advanced Settings is collapsed, its chevron sits beside the title, and its cards flow in the shared grid',
  async ({page}) => {
    await resetPolicy(page);
    await page.setViewportSize({width: 1440, height: 1000});
    await openDownloads(page);
    await expect(card(page).locator('.card-title').first()).toContainText('Download Behavior & Limits');
    const chevron = section(page).locator('.dp-settings-disclosure');
    await expect(chevron).toHaveAttribute('aria-expanded', 'false');
    await expect(section(page).locator('.dp-settings-subsection-body')).toBeHidden();
    // Island -> ordinary section spacing -> Advanced Settings: no empty band
    // above the header and no divider beneath it.
    const flow = await card(page).evaluate(node => {
      const island = node.querySelector('.dp-settings-download-engine-row');
      const subsection = node.querySelector('.dp-settings-subsection');
      const header = subsection.querySelector('.dp-settings-subsection-header');
      return {adjacent: island.nextElementSibling === subsection,
              gap: subsection.getBoundingClientRect().top - island.getBoundingClientRect().bottom,
              divider: parseFloat(getComputedStyle(header).borderBottomWidth)};
    });
    expect(flow.adjacent).toBe(true);
    expect(flow.gap).toBeGreaterThan(0);
    expect(flow.gap).toBeLessThanOrEqual(16);
    expect(flow.divider).toBe(0);

    const adjacency = await section(page).locator('.dp-settings-subsection-header').evaluate(header => {
      const title = header.querySelector('.dp-settings-subsection-title').getBoundingClientRect();
      const button = header.querySelector('.dp-settings-disclosure').getBoundingClientRect();
      return {gap: button.left - title.right, headerRight: header.getBoundingClientRect().right,
              buttonRight: button.right};
    });
    expect(adjacency.gap).toBeGreaterThanOrEqual(0);
    expect(adjacency.gap).toBeLessThanOrEqual(16);
    expect(adjacency.headerRight - adjacency.buttonRight).toBeGreaterThan(200);  // not pushed to the far edge

    await chevron.click();
    await expect(chevron).toHaveAttribute('aria-expanded', 'true');
    const grid = section(page).locator('.dp-settings-tuning-grid');
    await expect(grid).toHaveAttribute('data-tuning-lanes', '8');
    // Three relations: the local-network pair, the two provider intervals and
    // the resolution retry count with its delay.
    await expect(grid.locator(':scope > .dp-settings-tuning-group')).toHaveCount(3);
    // The two local-network cells are one shared tuning relation: outlined
    // while THAT pair is whole on one row, withdrawn only once the pair itself
    // has to split.
    const group = grid.locator(':scope > .dp-settings-tuning-group')
      .filter({has: page.locator('[data-setting="private_lan_connections"]')});
    await expect(group).toHaveCount(1);
    await expect(group).toHaveAttribute('data-tuning-span', '2');
    await expect(group.locator('[data-setting="private_lan_connections"]')).toHaveCount(1);
    await expect(group.locator('[data-setting="skip_private_lan_confirmation"]')).toHaveCount(1);
    await expect(group.locator('[data-setting="material_checkpoint_interval_seconds"]')).toHaveCount(0);
    const outlineOf = el => parseFloat(getComputedStyle(el).outlineWidth);
    expect(await group.evaluate(outlineOf)).toBeGreaterThan(0);
    const cells = await grid.evaluate(el => Array.from(el.querySelectorAll('.dp-settings-field')).map(child => {
      const box = child.getBoundingClientRect();
      return {top: Math.round(box.top), left: box.left, width: box.width, text: child.textContent};
    }));
    expect(cells).toHaveLength(8);
    // Its own cards plus the global provider intervals and resolution retries;
    // Preferred Subtitle Language is the Media Downloads card's alone.
    for (const label of ['Material Checkpoint Interval', 'Graceful Stop Timeout',
      'Local Network Connections', 'Skip Local Connection Confirmation',
      'Provider Poll Interval (seconds)', 'Full Sync Interval (minutes)',
      'Resolution Failure Retries', 'Retry Delay (minutes)']) {
      expect(cells.some(cell => cell.text.includes(label)), label).toBe(true);
    }
    expect(cells.some(cell => cell.text.includes('Subtitle'))).toBe(false);
    // Horizontal flow: at least two cards share the first row, left to right,
    // and none of them is stretched edge-to-edge.
    const firstRow = cells.filter(cell => Math.abs(cell.top - cells[0].top) < 4);
    expect(firstRow.length).toBeGreaterThan(1);
    expect(firstRow[1].left).toBeGreaterThan(firstRow[0].left);
    const gridWidth = await grid.evaluate(el => el.getBoundingClientRect().width);
    for (const cell of cells) expect(cell.width).toBeLessThan(gridWidth * 0.9);

    // Narrower: the set wraps, but the pair is still whole on one row, so its
    // relation is still drawn.
    await page.setViewportSize({width: 700, height: 1000});
    const pairRows = () => group.evaluate(el => new Set(Array.from(el.querySelectorAll('.dp-settings-field'),
      cell => Math.round(cell.getBoundingClientRect().top))).size);
    await expect.poll(pairRows).toBe(1);
    expect(await group.evaluate(outlineOf)).toBeGreaterThan(0);
    // A region too narrow for the pair itself: the pair splits and its
    // relation is simply not drawn.
    await grid.evaluate(el => { el.style.width = '300px'; });
    await expect.poll(pairRows).toBe(2);
    expect(await group.evaluate(outlineOf)).toBe(0);
    await grid.evaluate(el => { el.style.width = ''; });
  });

test('every top-level Downloads card keeps the one sibling-card gap, group card included', async ({page}) => {
  await openDownloads(page);
  const gaps = await page.locator('.dp-settings-panel[data-panel="downloads"]').evaluate(panel => {
    const cards = Array.from(panel.children);
    return cards.slice(1).map((next, index) => ({
      pair: `${cards[index].className} -> ${next.className}`,
      gap: next.getBoundingClientRect().top - cards[index].getBoundingClientRect().bottom,
    }));
  });
  expect(gaps.length).toBeGreaterThanOrEqual(3);
  // Transfer Method Settings (a group card) -> Disk Space & Recovery included.
  expect(gaps.some(entry => /dp-executor-tuning-group/.test(entry.pair.split(' -> ')[0])
    && /dp-settings-download-recovery-card/.test(entry.pair.split(' -> ')[1]))).toBe(true);
  for (const entry of gaps) expect(Math.abs(entry.gap - gaps[0].gap), entry.pair).toBeLessThanOrEqual(0.5);
  expect(gaps[0].gap).toBeGreaterThan(0);
});

test('Local Network Connections persists immediately and gates Skip Confirmation without erasing it',
  async ({page}) => {
    // Skip was chosen earlier while LAN access is off: stored, but inactive.
    const seeded = await page.request.patch('/api/transfer-policy', {data: {
      private_lan_connections: false, skip_private_lan_confirmation: true}});
    expect(seeded.ok()).toBe(true);
    await openDownloads(page);
    await section(page).locator('.dp-settings-disclosure').click();
    const lan = page.locator('[data-setting="private_lan_connections"]');
    const skip = page.locator('[data-setting="skip_private_lan_confirmation"]');
    await expect(lan).not.toBeChecked();
    await expect(skip).toBeDisabled();
    await expect(skip).toBeChecked();  // the stored preference is shown, not erased
    await expect(skip.locator('xpath=ancestor::div[contains(@class,"dp-settings-field")][1]'))
      .toHaveClass(/\bis-disabled\b/);

    const accepted = page.waitForResponse(response => response.url().endsWith('/api/transfer-policy')
      && response.request().method() === 'PATCH');
    await lan.locator('xpath=ancestor::div[contains(@class,"dp-settings-field")][1]//label[contains(@class,"dp-settings-engine-tuning-toggle-control")]').click();
    const response = await accepted;
    expect(response.ok()).toBe(true);
    const body = await response.json();
    expect(body.private_lan_connections).toBe(true);
    expect(body.skip_private_lan_confirmation).toBe(true);  // re-enabling restores the old preference
    await expect(skip).toBeEnabled();
    await expect(skip).toBeChecked();
    expect(JSON.parse(response.request().postData())).toEqual({private_lan_connections: true});
  });

test('the numeric cards commit at the changed-blur boundary through the canonical scope', async ({page}) => {
  await resetPolicy(page);
  await openDownloads(page);
  await section(page).locator('.dp-settings-disclosure').click();
  const field = page.locator('[data-setting="material_checkpoint_interval_seconds"]');
  await expect(field).toHaveValue('5');
  const accepted = page.waitForResponse(response => response.url().endsWith('/api/transfer-policy')
    && response.request().method() === 'PATCH');
  await field.fill('12');
  await field.blur();
  const response = await accepted;
  expect(JSON.parse(response.request().postData())).toEqual({material_checkpoint_interval_seconds: 12});
  expect((await response.json()).material_checkpoint_interval_seconds).toBe(12);
});

test('an explicit private-LAN link waits for the per-transfer confirmation; Cancel admits nothing and writes no setting',
  async ({page}) => {
    const policy = await page.request.patch('/api/transfer-policy', {data: {
      private_lan_connections: true, skip_private_lan_confirmation: false}});
    expect(policy.ok()).toBe(true);
    const link = 'http://192.168.77.5/dp-lan-confirmation.bin';
    const transferCount = async () => {
      const response = await page.request.get('/api/torrents?limit=200');
      const listed = await response.json();
      return (Array.isArray(listed) ? listed : listed.items || listed.torrents || [])
        .filter(item => String(item.name || item.display_name || '').includes('dp-lan-confirmation')).length;
    };
    const before = await transferCount();
    await page.goto('/');
    const input = page.locator('#q-transfer-input');
    await input.fill(link);
    await page.locator('#btn-add-transfer').click();

    const dialog = page.locator('.dp-modal-dialog');
    await expect(dialog.locator('.dp-modal-title')).toHaveText('Connect to a local network address?');
    await expect(dialog).toContainText('private network');
    await expect(dialog).toContainText('this transfer only');
    await expect(dialog.locator('input[type="checkbox"]')).toHaveCount(0);  // no "remember" in the modal
    await dialog.locator('[data-modal-cancel]').click();
    await expect(dialog).toHaveCount(0);
    await expect(input).toHaveValue(link);
    expect(await transferCount()).toBe(before);
    const unchanged = await (await page.request.get('/api/transfer-policy')).json();
    expect(unchanged.skip_private_lan_confirmation).toBe(false);
    expect(unchanged.private_lan_connections).toBe(true);

    const submitted = page.waitForRequest(request => request.url().endsWith('/api/links/add')
      && JSON.parse(request.postData() || '{}').allow_local_network === true);
    await page.locator('#btn-add-transfer').click();
    await dialog.locator('[data-modal-accept]').click();
    const allowed = await submitted;
    expect(JSON.parse(allowed.postData()).links).toEqual([link]);
    const admitted = await (await allowed.response()).json();
    const id = admitted.torrent_id || admitted.id;
    expect(id).toBeTruthy();
    expect((await (await page.request.get('/api/transfer-policy')).json()).skip_private_lan_confirmation).toBe(false);
    await page.request.delete(`/api/torrents/${id}`);
  });

/* Settings Batch 1, Item 2: the dependent cell's EXISTING fade begins on the
 * operator's click, not when the server answers -- while whether Skip can be
 * USED stays the projection of accepted policy. The real write is held so the
 * difference between the two moments is observable. */
const lanSwitch = page => page.locator('label[for="dp-settings-field-private-lan-connections"].dp-settings-engine-tuning-toggle-control');
const skipCell = page => page.locator('#dp-settings-field-skip-private-lan-confirmation')
  .locator('xpath=ancestor::div[contains(@class,"dp-settings-field")][1]');

async function openAdvancedLan(page) {
  await openDownloads(page);
  await section(page).locator('.dp-settings-disclosure').click();
  await expect(page.locator('#dp-settings-field-private-lan-connections')).toBeAttached();
}

/* Hold every transfer-policy write until released (or refuse it). */
async function holdPolicyWrites(page, {refuse = false} = {}) {
  const held = [];
  await page.route(url => url.pathname === '/api/transfer-policy', async route => {
    if (route.request().method() !== 'PATCH') return route.fallback();
    await new Promise(resolve => held.push({body: route.request().postDataJSON(), resolve}));
    if (refuse) return route.fulfill({status: 500, contentType: 'application/json',
      body: JSON.stringify({detail: 'Refused by the test.'})});
    return route.continue();
  });
  return held;
}

test('the Skip cell begins its fade on the click and becomes usable only when the server accepts', async ({page}) => {
  await resetPolicy(page);
  await openAdvancedLan(page);
  const skip = page.locator('#dp-settings-field-skip-private-lan-confirmation');
  await expect(skip).toBeDisabled();
  const held = await holdPolicyWrites(page);

  await lanSwitch(page).click();
  await expect.poll(() => held.length).toBe(1);
  // Before any answer: the cell is no longer drawn unavailable and its fade is
  // under way -- but the control cannot be used yet.
  await expect(skipCell(page)).not.toHaveClass(/\bis-disabled\b/);
  await expect.poll(() => skipCell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeGreaterThan(0.6);
  await expect(skip).toBeDisabled();
  held[0].resolve();
  await expect(skip).toBeEnabled();

  // Turning it off makes Skip unusable and starts the fade at once.
  await lanSwitch(page).click();
  await expect.poll(() => held.length).toBe(2);
  await expect(skipCell(page)).toHaveClass(/\bis-disabled\b/);
  await expect(skip).toBeDisabled();
  held[1].resolve();
  await expect.poll(async () => (await (await page.request.get('/api/transfer-policy')).json()).private_lan_connections)
    .toBe(false);
});

test('a refused Local Network write turns the dependent cell back to the accepted state', async ({page}) => {
  await resetPolicy(page);
  await openAdvancedLan(page);
  const lan = page.locator('#dp-settings-field-private-lan-connections');
  const skip = page.locator('#dp-settings-field-skip-private-lan-confirmation');
  const held = await holdPolicyWrites(page, {refuse: true});
  await lanSwitch(page).click();
  await expect.poll(() => held.length).toBe(1);
  await expect(skipCell(page)).not.toHaveClass(/\bis-disabled\b/);
  held[0].resolve();
  // Rolled back: the switch, the cell's appearance and its usability all
  // return to what the server holds, and nothing is left half-shown.
  await expect(lan).not.toBeChecked();
  await expect(skipCell(page)).toHaveClass(/\bis-disabled\b/);
  await expect(skip).toBeDisabled();
  await expect.poll(() => skipCell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeCloseTo(0.45, 2);
  await expect(page.locator('#toasts .toast.error').last()).toBeVisible();
  expect((await (await page.request.get('/api/transfer-policy')).json()).private_lan_connections).toBe(false);
});

test('switching Local Network back before the answer arrives is written behind it and wins', async ({page}) => {
  await resetPolicy(page);
  await openAdvancedLan(page);
  const lan = page.locator('#dp-settings-field-private-lan-connections');
  const skip = page.locator('#dp-settings-field-skip-private-lan-confirmation');
  const held = await holdPolicyWrites(page);
  await lanSwitch(page).click();
  await expect.poll(() => held.length).toBe(1);
  await lanSwitch(page).click();                  // back to the stored value, first write unanswered
  await expect(skipCell(page)).toHaveClass(/\bis-disabled\b/);
  held[0].resolve();
  await expect.poll(() => held.length).toBe(2);   // the reversal is a real write, on the same lane
  expect(held.map(entry => entry.body)).toEqual([{private_lan_connections: true}, {private_lan_connections: false}]);
  held[1].resolve();
  await expect.poll(async () => (await (await page.request.get('/api/transfer-policy')).json()).private_lan_connections)
    .toBe(false);
  await expect(lan).not.toBeChecked();
  await expect(skip).toBeDisabled();
  await expect(skipCell(page)).toHaveClass(/\bis-disabled\b/);
  expect(await page.evaluate(() => window.DPSettingsPersistence.baseline(
    document.getElementById('dp-settings-field-private-lan-connections')))).toBe('0');
});

test('leaving the tab while the Local Network write is pending shows the accepted state on return', async ({page}) => {
  await resetPolicy(page);
  await openAdvancedLan(page);
  const held = await holdPolicyWrites(page);
  await lanSwitch(page).click();
  await expect.poll(() => held.length).toBe(1);
  await page.locator('#view-settings [data-tab="sources"]:not(.dp-motion-still *)').click();
  held[0].resolve();
  await expect.poll(async () => (await (await page.request.get('/api/transfer-policy')).json()).private_lan_connections)
    .toBe(true);
  await page.locator('#view-settings [data-tab="downloads"]:not(.dp-motion-still *)').click();
  await expect(page.locator('#dp-settings-field-private-lan-connections')).toBeChecked();
  await expect(page.locator('#dp-settings-field-skip-private-lan-confirmation')).toBeEnabled();
  await expect(skipCell(page)).not.toHaveClass(/\bis-disabled\b/);
  await resetPolicy(page);
});
