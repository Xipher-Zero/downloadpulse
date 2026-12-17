const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');

/* DP 1.0.13 work item G -- the topbar and the browser tab consume ONE neutral
 * aggregate download-throughput fact. Nothing generic polls an executor. */

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));
}

/** Serve the neutral runtime facts and record every request path: the speed
 *  and cap from the throughput read, the occupancy from runtime-status. */
async function runtimeStatus(page, value, seen) {
  await page.route(url => url.pathname.startsWith('/api/'), route => {
    const path = route.request().url().replace(/^https?:\/\/[^/]+/, '').split('?')[0];
    if (seen) seen.push(path);
    if (path === '/api/execution/runtime-status') {
      return route.fulfill({status: 200, contentType: 'application/json',
        body: JSON.stringify({ok: true, ...value})});
    }
    if (path === '/api/execution/throughput') {
      return route.fulfill({status: 200, contentType: 'application/json',
        body: JSON.stringify({ok: true, download_bytes_per_second: value.download_bytes_per_second,
          max_download_bytes_per_second: value.max_download_bytes_per_second})});
    }
    return route.fallback();
  });
}

test('the topbar shows the neutral aggregate speed, slots and cap', async ({page}) => {
  await isolateExternalFonts(page);
  const seen = [];
  await runtimeStatus(page, {download_bytes_per_second: 5 * 1024 * 1024,
    active_execution_slots: 2, max_download_bytes_per_second: 10 * 1024 * 1024}, seen);
  await page.goto('/');
  await expect(page.locator('#runtime-badge-speed')).toContainText('5', {timeout: 10000});
  await expect(page.locator('#runtime-badge-active')).toHaveText('2');
  await expect(page.locator('#runtime-badge-limit')).toContainText('10');
  // No generic presentation poll reaches an executor-specific route.
  expect(seen.filter(path => path.includes('/aria2/global-stat'))).toEqual([]);
  expect(seen.filter(path => path.includes('/aria2/global-options'))).toEqual([]);
});

test('the browser tab speed is the exact same neutral value as the topbar', async ({page}) => {
  await isolateExternalFonts(page);
  await runtimeStatus(page, {download_bytes_per_second: 3 * 1024 * 1024,
    active_execution_slots: 1, max_download_bytes_per_second: 0});
  await page.goto('/');
  // Give the title an active transfer to describe.
  await page.evaluate(() => updateOperatorTitle({by_status: {downloading: 1}, operator_active_progress_pct: 40}));
  await expect(page.locator('#runtime-badge-speed')).toContainText('3', {timeout: 10000});
  const badge = (await page.locator('#runtime-badge-speed').textContent()).replace(/\s+/g, '');
  await expect.poll(() => page.title()).toContain(badge);
  const state = await page.evaluate(() => _runtimeStatusState.liveBps);
  expect(state).toBe(3 * 1024 * 1024);
});

test('throughput settles to zero rather than retaining the last sampled speed', async ({page}) => {
  await isolateExternalFonts(page);
  let current = {download_bytes_per_second: 8 * 1024 * 1024,
    active_execution_slots: 3, max_download_bytes_per_second: 0};
  await page.route(url => ['/api/execution/runtime-status', '/api/execution/throughput'].includes(url.pathname),
    route => route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({ok: true, ...current})}));
  await page.goto('/');
  await expect(page.locator('#runtime-badge-speed')).toContainText('8', {timeout: 10000});
  current = {download_bytes_per_second: 0, active_execution_slots: 0, max_download_bytes_per_second: 0};
  await expect(page.locator('#runtime-badge-speed')).toContainText('0 KB/s', {timeout: 10000});
  await expect(page.locator('#runtime-badge-active')).toHaveText('0');
});

test('no generic presentation identifier is named after an executor', async ({page}) => {
  await isolateExternalFonts(page);
  await page.goto('/');
  const leaked = await page.evaluate(() => {
    const ids = [...document.querySelectorAll('#topbar [id]')].map(el => el.id);
    const classes = [...document.querySelectorAll('#topbar *')]
      .flatMap(el => [...el.classList]);
    return [...ids, ...classes].filter(name => /aria2|sab|nzb/i.test(name));
  });
  expect(leaked).toEqual([]);
  // The retired, executor-named global owner is gone -- not aliased.
  const retired = await page.evaluate(() => ['_aria2BadgeState', 'updateAria2TopbarBadge',
    'loadAria2TopbarStat', 'loadAria2SpeedLimit', 'loadAria2Runtime', '_setAria2Speed',
    'toggleAria2SpeedCapMenu', 'applyAria2TopbarSpeedCap']
    .filter(name => typeof window[name] !== 'undefined'));
  expect(retired).toEqual([]);
  // ...and the neutral owner that replaced it exists exactly once.
  expect(await page.evaluate(() => typeof window.updateRuntimeStatusBadge)).toBe('function');
});

test('the speed cap menu still writes through the neutral runtime-limit surface', async ({page}) => {
  await isolateExternalFonts(page);
  const writes = [];
  await page.route(url => url.pathname === '/api/execution/runtime-limits', route => {
    writes.push(route.request().method());
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({ok: true, configured: {max_download_bytes_per_second: 1048576},
        effective: {max_download_bytes_per_second: 1048576}, last_apply_error: null})});
  });
  await page.goto('/');
  await page.locator('#runtime-cap-toggle').click();
  await page.locator('#runtime-cap-menu [data-cap-bps="1048576"]').click();
  await expect.poll(() => writes).toContain('PATCH');
});

/* Tyler second pass, E05: the Maximum concurrent downloads quick control.
 * Three values are never confused: the ACCEPTED value (the server's answer),
 * the PENDING submission, and the operator's DRAFT. Every write is held here
 * until the test answers it, so delayed answers, refusals and the order of
 * events are the test's to choose; the server's own value is set first. */
async function holdPolicyWrites(page) {
  const writes = [];
  await page.route(url => url.pathname === '/api/transfer-policy', async route => {
    if (route.request().method() !== 'PATCH') return route.fallback();
    const asked = JSON.parse(route.request().postData() || '{}').max_concurrent_executions;
    const answer = await new Promise(resolve => writes.push({asked, answer: resolve}));
    if (answer.refuse) {
      return route.fulfill({status: 400, contentType: 'application/json',
        body: JSON.stringify({detail: 'Refused by the server.'})});
    }
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({ok: true, max_concurrent_executions: answer.value ?? asked})});
  });
  return writes;
}

async function openConcurrency(page, start = 3) {
  const seeded = await page.request.patch('/api/transfer-policy', {data: {max_concurrent_executions: start}});
  expect(seeded.ok()).toBe(true);
  await isolateExternalFonts(page);
  const writes = await holdPolicyWrites(page);
  await page.goto('/');
  await page.locator('#runtime-concurrency-toggle').click();
  const field = page.locator('#runtime-concurrency-value');
  await expect(field).toHaveValue(String(start));
  return {writes, field};
}

const accepted = page => page.evaluate(() => DPProcessingPresentation.configuredMaxConcurrency());

test('a delayed answer never overwrites a newer draft, which commits at its own Enter', async ({page}) => {
  const {writes, field} = await openConcurrency(page);
  await page.locator('#runtime-concurrency-menu [data-step="1"]').click();
  await expect.poll(() => writes.map(write => write.asked)).toEqual([4]);
  await field.fill('9');                       // a newer draft while 4 is on its way
  writes[0].answer({});
  await expect.poll(() => accepted(page)).toBe(4);
  await expect(field).toHaveValue('9');        // the draft stays as typed
  await expect(page.locator('#runtime-badge-max')).toHaveText('4');
  await field.press('Enter');
  await expect.poll(() => writes.map(write => write.asked)).toEqual([4, 9]);
  writes[1].answer({});
  await expect.poll(() => accepted(page)).toBe(9);
  await expect(field).toHaveValue('9');
  await expect(page.locator('#runtime-badge-max')).toHaveText('9');
  await expect(page.locator('#runtime-concurrency-menu')).toBeVisible();   // no Apply; it stays open
});

test('rapid adjustments write one value at a time, the newest last', async ({page}) => {
  const {writes, field} = await openConcurrency(page);
  const plus = page.locator('#runtime-concurrency-menu [data-step="1"]');
  await plus.click();
  await plus.click();
  await plus.click();
  await expect(field).toHaveValue('6');
  await expect.poll(() => writes.length).toBe(1);   // never a second write in flight
  writes[0].answer({});
  await expect.poll(() => writes.map(write => write.asked)).toEqual([4, 6]);
  await expect(field).toHaveValue('6');             // the older answer did not land over it
  writes[1].answer({});
  await expect.poll(() => accepted(page)).toBe(6);
  await expect(field).toHaveValue('6');
});

test('a refusal shows the server value, never the value asked for, but keeps a newer draft', async ({page}) => {
  const {writes, field} = await openConcurrency(page);
  const plus = page.locator('#runtime-concurrency-menu [data-step="1"]');
  await plus.click();
  await expect.poll(() => writes.length).toBe(1);
  writes[0].answer({refuse: true});
  await expect(page.locator('.toast').last()).toContainText('Refused by the server.');
  await expect(field).toHaveValue('3');
  expect(await accepted(page)).toBe(3);
  await expect(page.locator('#runtime-badge-max')).toHaveText('3');

  await plus.click();
  await expect.poll(() => writes.length).toBe(2);
  await field.fill('7');
  writes[1].answer({refuse: true});
  await expect(page.locator('.toast').last()).toContainText('Refused by the server.');
  await expect(field).toHaveValue('7');
  expect(await accepted(page)).toBe(3);
});

test('the quick control and the Settings field stay one accepted value', async ({page}) => {
  const {writes, field} = await openConcurrency(page);
  await page.keyboard.press('Escape');
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await motionSettled(page, '#content');
  await page.locator('#view-settings [data-tab="downloads"]:not(.dp-motion-still *)').click();
  const setting = page.locator('[data-commit-key="aria2_max_active_downloads"]');
  await expect(setting).toHaveValue('3');

  // Topbar -> Settings: the accepted answer reaches the clean Settings field.
  await page.locator('#runtime-concurrency-toggle').click();
  await page.locator('#runtime-concurrency-menu [data-step="1"]').click();
  await expect.poll(() => writes.length).toBe(1);
  writes[0].answer({});
  await expect(setting).toHaveValue('4');

  // Settings -> topbar: a Settings commit is what the reopened control shows.
  await page.keyboard.press('Escape');
  await setting.fill('6');
  await setting.blur();
  await expect.poll(() => writes.map(write => write.asked)).toEqual([4, 6]);
  writes[1].answer({});
  await expect.poll(() => accepted(page)).toBe(6);
  await page.locator('#runtime-concurrency-toggle').click();
  await expect(field).toHaveValue('6');
  await expect(page.locator('#runtime-badge-max')).toHaveText('6');
});
