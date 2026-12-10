// The one search lifecycle (ui-search.js, DPSearch) on Downloads and the
// Activity Log: which answer is shown under which typed text, what the
// operator is told, that the search box keeps its value, focus and caret, and
// that searching never moves the page or repeats itself.
const { test, expect } = require('@playwright/test');
const { pauseClockBeforeBoot } = require('./page-clock');

const meta = (query, extra = {}) => ({
  query: query || null, mode: query ? 'text' : 'none', transfer_id: null, status: 'complete', pending: 0,
  finality: 'exact', notice: null, ...extra,
});
const invalid = (message, named = null) => ({status: 400, contentType: 'application/json',
  body: JSON.stringify({detail: {code: 'invalid_query', message, ...(named || {})}})});
// The real server's too-short refusal names its words (core/search_contract.py):
// the one refusal the search owner holds until the typing has rested.
const TOO_SHORT = 'Search needs at least 3 characters, or a transfer ID like #580.';
const tooShort = () => invalid(TOO_SHORT, {message_code: 'search.too_short', params: {count: 3}});

function transfer(id, name) {
  return {id, name, display_name: name, hash: `hash-${id}`, status: 'completed', progress: 100, size_bytes: 1024,
    created_at: '2026-10-01T12:00:00Z', completed_at: '2026-10-01T12:05:00Z', source: 'direct_link', label: null,
    source_failure_count: 0};
}
const NAMES = ['alpha one', 'alpha two', 'bravo one', 'charlie one'];

async function ready(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.goto('/');
  await page.waitForFunction(() => window.DPSearch && window.DPActivityLog && typeof window.loadTorrents === 'function');
}

// Downloads' list read, answered by ``respond`` (which may hold an answer back).
async function routeDownloads(page, respond) {
  const requests = [];
  await page.route('**/api/torrents?*', async route => {
    const url = new URL(route.request().url());
    if (!url.searchParams.has('offset')) return route.fallback();
    const search = url.searchParams.get('search') || '';
    requests.push(search);
    return respond(route, search);
  });
  return requests;
}
function listAnswer(search) {
  const items = NAMES.map((name, index) => transfer(index + 1, name)).filter(item => item.name.includes(search));
  return {status: 200, contentType: 'application/json', body: JSON.stringify({items, total: items.length, search: meta(search)})};
}
async function openDownloads(page) {
  await page.evaluate(() => nav(document.querySelector('[data-view="torrents"]')));
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
}
const rowNames = page => page.locator('#t-tbody .t-name').allTextContents();

test('Downloads shows only the newest answer, under the text that asked for it', async ({ page }) => {
  // The page's clock moves only when this test moves it, so no request
  // timeout can end the held answer: the newer search must not wait for it.
  await pauseClockBeforeBoot(page);
  await ready(page);
  const held = [];
  await routeDownloads(page, (route, search) => {
    if (search === 'alpha') return new Promise(resolve => held.push(() => resolve(route.fulfill(listAnswer(search)).catch(() => {}))));
    return route.fulfill(listAnswer(search));
  });
  await openDownloads(page);
  const box = page.locator('#torrent-search');
  await box.click();
  await box.pressSequentially('alpha', {delay: 20});
  await page.clock.runFor(250);
  await expect.poll(() => held.length).toBe(1);
  await box.fill('');
  await box.pressSequentially('bravo', {delay: 20});
  await page.clock.runFor(250);
  await expect.poll(() => rowNames(page)).toEqual(['bravo one']);
  // The slow, older answer, if it still arrives, is discarded.
  held.forEach(release => release());
  await page.waitForTimeout(300);
  expect(await rowNames(page)).toEqual(['bravo one']);
  await expect(page.locator('#torrent-page-info')).toHaveText('Showing 1 matching download');
  await expect(box).toBeFocused();
  await expect(box).toHaveValue('bravo');
  expect(await box.evaluate(input => input.selectionStart)).toBe(5);
});

test('Downloads: a refresh while typing keeps the committed query, the typing and the focus', async ({ page }) => {
  await ready(page);
  const requests = await routeDownloads(page, (route, search) => route.fulfill(listAnswer(search)));
  await openDownloads(page);
  const box = page.locator('#torrent-search');
  await box.fill('alpha');
  await expect.poll(() => rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await box.click();
  await box.press('End');
  await box.press('Backspace');
  await box.pressSequentially('XYZ');
  // An incidental refresh (SSE, the 15 s poll) arrives mid-edit.
  const before = requests.length;
  await page.evaluate(() => window.loadTorrents());
  await expect.poll(() => requests.length).toBeGreaterThan(before);
  expect(requests[before]).toBe('alpha');
  await expect(box).toBeFocused();
  await expect(box).toHaveValue('alphXYZ');
  expect(await box.evaluate(input => input.selectionStart)).toBe(7);
  // Then the edit commits on its own.
  await expect.poll(() => requests.at(-1)).toBe('alphXYZ');
});

test('Downloads: an invalid query is explained and the last accepted results stay labelled', async ({ page }) => {
  await ready(page);
  const requests = await routeDownloads(page, (route, search) => (
    search === 'ab' ? route.fulfill(tooShort()) : route.fulfill(listAnswer(search))));
  await openDownloads(page);
  const box = page.locator('#torrent-search');
  await box.fill('alpha');
  await expect.poll(() => rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await box.fill('ab');
  await expect(page.locator('.toast', {hasText: 'Results are still for “alpha”.'})).toHaveCount(1);
  await expect(box).toHaveAttribute('aria-invalid', 'true');
  // Asked once, rejected, and the accepted query asked again.
  expect(requests.filter(search => search === 'ab')).toHaveLength(1);
  expect(requests.slice(requests.indexOf('ab') + 1).every(search => search === 'alpha')).toBe(true);
  expect(await rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await expect(page.locator('#torrent-page-info')).toHaveText('Showing all 2 matching downloads');
  await expect(box).toHaveValue('ab');
  await expect(box).toBeFocused();
  // Typing again clears the rejection; Enter commits at once.
  await box.pressSequentially('c');
  await expect(box).toHaveAttribute('aria-invalid', 'false');
  await box.press('Enter');
  await expect.poll(() => requests.at(-1)).toBe('abc');
  await expect(box).toHaveAttribute('aria-invalid', 'false');
});

test('Activity Log shares the lifecycle: newest answer only, invalid explained, focus kept', async ({ page }) => {
  await ready(page);
  const held = [];
  const requests = [];
  await page.route('**/api/events?*', async route => {
    const search = new URL(route.request().url()).searchParams.get('search') || '';
    requests.push(search);
    if (search === 'ab') return route.fulfill(tooShort());
    const body = JSON.stringify({items: search ? [{id: search.length, occurred_at: '2026-10-01T12:00:00Z',
      category: 'transfer', type: 'transfer.synthetic', severity: 'info', message: `event for ${search}`}] : [],
      limit: 100, snapshot: 9, has_more: false, next_before: null, newer_available: false,
      search: meta(search, {finality: search ? 'bounded' : 'bounded'})});
    if (search === 'slow') return new Promise(resolve => held.push(() => resolve(route.fulfill({status: 200, contentType: 'application/json', body}))));
    return route.fulfill({status: 200, contentType: 'application/json', body});
  });
  await page.evaluate(() => nav(document.querySelector('[data-view="events"]')));
  const box = page.locator('#ev-search');
  await box.click();
  await box.pressSequentially('slow', {delay: 20});
  await expect.poll(() => held.length).toBe(1);
  await box.fill('quick');
  await expect(page.locator('#event-list .emsg')).toHaveText(['event for quick']);
  held.forEach(release => release());
  await page.waitForTimeout(300);
  await expect(page.locator('#event-list .emsg')).toHaveText(['event for quick']);
  await box.fill('ab');
  await expect(page.locator('.toast', {hasText: 'Results are still for “quick”.'})).toHaveCount(1);
  // The refused text was asked once and then only "quick" was read: the re-read that keeps its results,
  // and any live catch-up of the same investigation (Activity Log follows the journal while live) --
  // never the last request by position (run 48406740893: ab, quick, quick).
  const refused = requests.lastIndexOf('ab');
  expect(requests.filter(search => search === 'ab'), 'the refused text was asked once').toHaveLength(1);
  await expect.poll(() => requests.length - refused - 1, 'the kept search is read again').toBeGreaterThan(0);
  const after = requests.slice(refused + 1);
  expect(after.every(search => search === 'quick'), `after the refusal, only the kept search is read: ${after}`).toBe(true);
  await expect(page.locator('#event-list .emsg')).toHaveText(['event for quick']);
  await expect(box).toBeFocused();
  await expect(box).toHaveValue('ab');
});

// Every toast the page raises, in order (a toast leaves the page on its own timer).
async function recordToasts(page) {
  await page.evaluate(() => {
    window.__toasts = [];
    new MutationObserver(records => records.forEach(record => record.addedNodes.forEach(node => {
      if (node instanceof HTMLElement && node.classList.contains('toast')) window.__toasts.push(node.textContent);
    }))).observe(document.body, {childList: true, subtree: true});
  });
  return () => page.evaluate(() => window.__toasts.filter(text => text.includes('Search needs at least 3 characters')));
}

test('BEH-02: too short is told 2,000 ms after the last edit, once; a change restarts it, clearing or leaving drops it', async ({ page }) => {
  // The page's clock moves only when this test moves it.
  await pauseClockBeforeBoot(page);
  await ready(page);
  const requests = await routeDownloads(page, (route, search) => (
    search && search.length < 3 ? route.fulfill(tooShort()) : route.fulfill(listAnswer(search))));
  await openDownloads(page);
  const told = await recordToasts(page);
  const box = page.locator('#torrent-search');
  // The server's refusal has arrived: the box says so (aria-invalid) once the edit is committed.
  const refused = async query => {
    await expect.poll(() => requests.includes(query)).toBe(true);
    await expect(box).toHaveAttribute('aria-invalid', 'true');
  };

  // Typed, committed after 250 ms and refused at once -- but not told until
  // 2,000 ms after the last edit: nothing at 1,999 ms, one toast at 2,000 ms.
  await box.click();
  await box.pressSequentially('ab');
  await page.clock.runFor(250);
  await refused('ab');
  await page.clock.runFor(1749);
  expect(await told()).toEqual([]);
  await page.clock.runFor(1);
  await expect.poll(told).toHaveLength(1);
  expect((await told())[0]).toContain('Showing all downloads.');
  // The same text asked again (Enter) is not told again.
  const asked = requests.length;
  await box.press('Enter');
  await expect.poll(() => requests.length).toBeGreaterThan(asked);
  await page.clock.runFor(5000);
  expect(await told()).toHaveLength(1);

  // An edit restarts the wait: 'c' refused at 1,000 ms is never told; 'cd' typed
  // then is told 2,000 ms after that edit, not after the first.
  await box.fill('');
  await page.clock.runFor(250);
  await box.pressSequentially('c');
  await page.clock.runFor(250);
  await refused('c');
  await page.clock.runFor(750);
  await box.pressSequentially('d');
  await page.clock.runFor(250);
  await refused('cd');
  await page.clock.runFor(1749);
  expect(await told()).toHaveLength(1);
  await page.clock.runFor(1);
  await expect.poll(told).toHaveLength(2);
  await page.clock.runFor(5000);
  expect(await told()).toHaveLength(2);

  // Clearing drops a refusal not yet told.
  await box.fill('');
  await page.clock.runFor(250);
  await box.pressSequentially('ef');
  await page.clock.runFor(250);
  await refused('ef');
  await box.fill('');
  await page.clock.runFor(5000);
  expect(await told()).toHaveLength(2);

  // Leaving the page drops it too.
  await box.pressSequentially('gh');
  await page.clock.runFor(250);
  await refused('gh');
  await page.evaluate(() => nav(document.querySelector('[data-view="dashboard"]')));
  await page.clock.runFor(5000);
  expect(await told()).toHaveLength(2);

  // A valid search is not held: asked and shown 250 ms after the edit.
  await openDownloads(page);
  await box.fill('alpha');
  await page.clock.runFor(250);
  await expect.poll(() => rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await expect(box).toHaveAttribute('aria-invalid', 'false');
});

test('BEH-02: a refusal that arrives after the text was edited again is never told, nor marks the next answer invalid', async ({ page }) => {
  await pauseClockBeforeBoot(page);
  await ready(page);
  const late = [];
  const requests = await routeDownloads(page, (route, search) => {
    if (search === 'al') { late.push(route); return undefined; }
    return route.fulfill(listAnswer(search));
  });
  await openDownloads(page);
  const told = await recordToasts(page);
  const box = page.locator('#torrent-search');
  await expect.poll(() => rowNames(page)).toHaveLength(NAMES.length);

  // 'al' is committed and asked; its refusal is slow.
  await box.click();
  await box.pressSequentially('al');
  await page.clock.runFor(250);
  await expect.poll(() => late.length).toBe(1);
  // 'p' is typed, and only then does the refusal of 'al' arrive, before 'alp' commits.
  await box.pressSequentially('p');
  await page.clock.runFor(50);
  const asked = requests.length;
  await late[0].fulfill(tooShort());
  await expect.poll(() => requests.length).toBeGreaterThan(asked);   // the list asked for what it showed before
  // 'alp' commits and is answered; the refusal of a text already left is never told.
  await page.clock.runFor(200);
  await expect.poll(() => rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await page.clock.runFor(5000);
  expect(await told()).toEqual([]);
  await expect(box).toHaveValue('alp');
  await expect(box).toHaveAttribute('aria-invalid', 'false');
  await expect(box).not.toHaveAttribute('data-dp-search-state', 'invalid');
});

test('Both lists read the real server\'s one language', async ({ page }) => {
  await ready(page);
  await openDownloads(page);
  await page.locator('#torrent-search').fill('#0');
  await expect(page.locator('.toast', {hasText: 'Transfer IDs start at #1. Showing all downloads.'})).toHaveCount(1);
  await page.locator('#torrent-search').fill('58');
  await expect(page.locator('.toast', {hasText: 'Showing transfer #58 only'})).toHaveCount(1);
  await page.evaluate(() => nav(document.querySelector('[data-view="events"]')));
  await page.locator('#ev-search').fill('#0');
  await expect(page.locator('.toast', {hasText: 'Transfer IDs start at #1. Showing all events.'})).toHaveCount(1);
});

test('Searching never adds a line, moves the page or searches itself again', async ({ page }) => {
  await page.setViewportSize({width: 1440, height: 900});
  await ready(page);
  // Answers take a moment, as a real server's do.
  const requests = await routeDownloads(page, async (route, search) => {
    await new Promise(resolve => setTimeout(resolve, 150));
    return route.fulfill(listAnswer(search));
  });
  await openDownloads(page);
  await expect(page.locator('#torrent-search-status, #dp-activity-result-note, .dp-search-status')).toHaveCount(0);
  const geometry = () => page.evaluate(() => ['#torrent-search', '#view-torrents .dp-downloads-table-wrap', '#t-tbody']
    .map(selector => { const box = document.querySelector(selector).getBoundingClientRect(); return [Math.round(box.top), Math.round(box.height)]; }));
  await page.waitForTimeout(600);
  const before = await geometry();
  await page.locator('#torrent-search').fill('alpha');
  await expect.poll(() => rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await page.waitForTimeout(600);
  const settled = requests.length;
  const shifts = await page.evaluate(() => new Promise(resolve => {
    const seen = [];
    const observer = new ResizeObserver(entries => entries.forEach(entry => seen.push(entry.contentRect.height)));
    observer.observe(document.querySelector('#view-torrents .dp-downloads-table-wrap'));
    setTimeout(() => { observer.disconnect(); resolve(seen.length); }, 3000);
  }));
  // Three quiet seconds with the text left in the box: no request, no resize
  // beyond the observer's first report.
  expect(requests.length).toBe(settled);
  expect(shifts).toBeLessThanOrEqual(1);
  const after = await geometry();
  expect(after[0]).toEqual(before[0]);
  expect(after[1][0]).toEqual(before[1][0]);
  // A refresh with nothing changed shows the same answer and asks once.
  await page.evaluate(() => window.loadTorrents());
  await expect.poll(() => requests.length).toBe(settled + 1);
  await page.waitForTimeout(1000);
  expect(requests.length).toBe(settled + 1);
  expect(await rowNames(page)).toEqual(['alpha one', 'alpha two']);
  await expect(page.locator('#torrent-page-info')).toHaveText('Showing all 2 matching downloads');
});

test('Activity Log tells an index still catching up apart from text search that is unavailable', async ({ page }) => {
  await ready(page);
  let status = 'index_incomplete';
  await page.route('**/api/events?*', route => {
    const url = new URL(route.request().url());
    const search = url.searchParams.get('search') || '';
    const items = Array.from({length: 3}, (_, index) => ({id: 30 - index, occurred_at: '2026-10-01T12:00:00Z',
      category: 'transfer', type: 'transfer.synthetic', severity: 'info', message: `event ${index}`}));
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
      items, limit: 3, snapshot: 30, has_more: true, next_before: 28, more_after_next: true, newer_available: false,
      search: meta(search, {mode: search ? 'id_or_text' : 'none', status: search ? status : 'complete',
        pending: status === 'index_incomplete' ? 7 : 0, finality: search ? 'unproven' : 'bounded'})})});
  });
  await page.evaluate(() => nav(document.querySelector('[data-view="events"]')));
  const info = page.locator('#dp-activity-page-info');
  const last = page.locator('#dp-activity-page-btns button[aria-label^="Last page"]');
  await page.locator('#ev-search').fill('4242');
  await expect(info).toHaveText('Recent events are still being indexed; matches among them may be missing.');
  status = 'unavailable';
  await page.locator('#ev-search').fill('4243');
  await expect(info).toHaveText('Text search is unavailable on this installation; only the transfer ID was matched.');
  await expect(page.locator('.toast', {hasText: 'Text search is unavailable'})).toHaveCount(1);
  // Neither is described as the other, and neither line is a row of its own.
  await expect(info).not.toContainText('indexed');
  await expect(page.locator('#dp-activity-result-note, .dp-search-status')).toHaveCount(0);
  // Finality is its own fact: an unproven final page keeps Last unavailable either way.
  await expect(last).toBeDisabled();
  await expect(last).toHaveAttribute('aria-label', /^Last page unavailable: /);
  // A complete answer says neither.
  status = 'complete';
  await page.locator('#ev-search').fill('4244');
  await expect(info).toHaveText('');
});
