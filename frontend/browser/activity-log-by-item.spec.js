const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');

/* DP 1.0.12 WS7 (ENH-03): the Activity Log's By item view. The journal is
 * answered by the page itself -- the GET /events contract, chronological,
 * view=grouped and transfer=<id>, over a journal whose newest edge the test
 * moves -- and nothing is written to the shared backend. Controls are found by
 * role and accessible name or by their stable ids, never by incidental prose. */

const LIMIT = 50;

function journal() {
  const state = {top: 200, requests: []};
  // Transfer 1 holds most of the history (more than two pages); 2 and 3 share
  // the rest; every other tenth event names no transfer; event 30 is 1's and also concerns 9.
  const transferOf = id => (id === 30 ? 1 : id % 10 === 0 ? null : id % 4 === 0 ? 2 : id % 5 === 0 ? 3 : 1);
  const event = id => ({id, severity: id % 3 === 0 ? 'warning' : 'info', category: 'transfer', type: 'transfer.synthetic',
                        message: `Event ${id}${id % 6 === 0 ? ' needle' : ''}`, transfer_id: transferOf(id),
                        related_transfer_id: id === 30 ? 9 : null, name: null,
                        occurred_at: '2026-12-07T12:00:00Z', transfer_available: true});
  const matches = (q, e) => !q.search || e.message.includes(q.search);
  const member = (t, e) => e.transfer_id === t || e.related_transfer_id === t;
  const page = (q, items, more) => ({items, limit: Number(q.limit) || LIMIT, snapshot: q.snapshotValue, has_more: more,
    next_before: more ? (items.at(-1).newest_id || items.at(-1).event?.id || items.at(-1).id) : null,
    more_after_next: q.view === 'grouped' ? null : false, newer_available: state.top > q.snapshotValue,
    window_start: null, search: {text: q.search ? 'complete' : 'none', pending: 0, complete: true},
    ...(q.view === 'grouped' ? {view: 'grouped'} : {})});
  state.answer = q => {
    state.requests.push(q);
    q.snapshotValue = q.snapshot !== undefined ? Number(q.snapshot) : state.top;
    const limit = Number(q.limit) || LIMIT;
    const upper = q.before ? Math.min(q.snapshotValue, Number(q.before) - 1) : q.snapshotValue;
    const walk = [];
    for (let id = upper; id >= 1; id--) { const e = event(id); if (matches(q, e)) walk.push(e); }
    if (q.transfer) {
      const mine = walk.filter(e => member(Number(q.transfer), e));
      return page(q, mine.slice(0, limit), mine.length > limit);
    }
    if (q.view !== 'grouped') return page(q, walk.slice(0, limit), walk.length > limit);
    const entries = [], placed = new Set();
    const earlier = t => { for (let id = Number(q.before); id <= q.snapshotValue; id++) {
      const e = event(id); if (member(t, e) && matches(q, e)) return true; } return false; };
    let more = false;
    for (const e of walk) {
      const refs = [...new Set([e.transfer_id, e.related_transfer_id].filter(ref => ref !== null))];
      const fresh = refs.length ? refs.filter(ref => !placed.has(ref) && !(q.before && earlier(ref))) : ['event'];
      refs.forEach(ref => placed.add(ref));
      if (!fresh.length) continue;
      if (entries.length >= limit) { more = true; break; }
      for (const ref of fresh) {
        if (ref === 'event') { entries.push({kind: 'event', event: e}); continue; }
        let count = 0;
        for (let id = 1; id <= q.snapshotValue; id++) { const x = event(id); if (member(ref, x) && matches(q, x)) count++; }
        entries.push({kind: 'transfer', transfer_id: ref, newest_id: e.id, newest_at: e.occurred_at,
                      events: count, events_more: false, name: `Item ${ref}.bin`, name_parts: null,
                      available: ref !== 3, consolidated_into: ref === 9 ? 1 : null});
      }
    }
    return page(q, entries, more);
  };
  return state;
}

async function open(page, {view = 'grouped', search = ''} = {}) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route('**/api/events/stream', route => route.abort());
  const log = journal();
  await page.route('**/api/events?**', route => {
    const q = Object.fromEntries(new URL(route.request().url()).searchParams);
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(log.answer(q))});
  });
  await page.goto('/');
  await page.evaluate(() => { settingsData.activity_log_page_size = 50; });
  await page.evaluate(() => nav(document.querySelector('#sidebar .nav-item[data-view="events"]')));
  await expect(page.locator('#event-list .dp-activity-row').first()).toBeVisible();
  if (search) {
    await page.locator('#ev-search').fill(search);
    await page.locator('#ev-search').press('Enter');
  }
  if (view === 'grouped') {
    await page.locator('#ev-view').getByRole('button', {name: 'By item'}).click();
    await expect(page.locator('#event-list > .dp-activity-group').first()).toBeVisible();
  }
  return log;
}

const group = (page, id) => page.locator(`#event-list > .dp-activity-group[data-transfer-id="${id}"]`);
const toggle = (page, id) => group(page, id).locator('.dp-activity-group-toggle');
const region = (page, id) => group(page, id).locator('.dp-activity-group-events');
const pointing = (page, id) => toggle(page, id).locator('.dp-activity-group-chevron svg').evaluate(svg => {
  const m = new DOMMatrix(getComputedStyle(svg).transform);
  // Where the right-pointing glyph points once transformed: (1,0) through the matrix.
  const x = Math.round(m.a), y = Math.round(m.b);
  return x === 1 ? 'right' : x === -1 ? 'left' : y === 1 ? 'down' : 'up';
});
// Once its turn (a short transition) has ended.
const chevron = async (page, id) => {
  let last = null, same = 0;
  await expect.poll(async () => { const now = await pointing(page, id); same = now === last ? same + 1 : 0; last = now; return same; },
                    {intervals: [100]}).toBeGreaterThanOrEqual(2);
  return last;
};
const settle = page => page.waitForTimeout(1200);

test('By item: one group per transfer in newest-match order, standalone events between them, opened and closed from the keyboard', async ({page}) => {
  const log = await open(page);
  const view = page.locator('#ev-view');
  await expect(view.getByRole('button', {name: 'By item'})).toHaveAttribute('aria-pressed', 'true');
  await expect(view.getByRole('button', {name: 'Everything'})).toHaveAttribute('aria-pressed', 'false');
  // The walk: 200 is standalone, 199 transfer 1, 198 transfer 1 ... 196 transfer 2, 195 transfer 3; 30 brings 9.
  const order = await page.locator('#event-list > *').evaluateAll(nodes => nodes.slice(0, 4).map(node =>
    node.classList.contains('dp-activity-group') ? `T${node.dataset.transferId}` : node.querySelector('.dp-activity-message').textContent));
  expect(order).toEqual(['Event 200', 'T1', 'T2', 'T3']);
  expect(log.requests.filter(q => q.view === 'grouped')).toHaveLength(1);
  expect(log.requests.some(q => q.transfer)).toBe(false);             // nothing fetched ahead

  const head = toggle(page, 1);
  await expect(head).toHaveAttribute('aria-expanded', 'false');
  await expect(head).toHaveAttribute('aria-controls', 'dp-activity-group-1');
  await expect(region(page, 1)).toHaveAttribute('role', 'group');
  await expect(region(page, 1)).toBeHidden();
  expect(await chevron(page, 1)).toBe('right');
  expect((await head.boundingBox()).height).toBeGreaterThanOrEqual(44);
  await expect(group(page, 1).locator('.dp-activity-group-name')).toHaveText('Item 1.bin');
  await expect(group(page, 1).locator('.dp-activity-group-meta')).toContainText('#1');
  await expect(group(page, 3).locator('.dp-activity-group-meta')).toContainText('No longer available');

  await head.focus();
  await page.keyboard.press('Enter');
  await expect(head).toHaveAttribute('aria-expanded', 'true');
  await expect(region(page, 1)).toBeVisible();
  await expect(region(page, 1).locator('.dp-activity-row')).toHaveCount(50);
  expect(await chevron(page, 1)).toBe('down');
  const asked = log.requests.filter(q => q.transfer === '1');
  expect(asked).toHaveLength(1);
  expect(asked[0].snapshot).toBe('200');
  await page.keyboard.press('Space');
  await expect(head).toHaveAttribute('aria-expanded', 'false');
  await expect(region(page, 1)).toBeHidden();
  expect(await chevron(page, 1)).toBe('right');

  // An event naming two transfers sits in both; the merged one links to its owner.
  await toggle(page, 9).click();
  await expect(region(page, 9).locator('.dp-activity-row')).toHaveCount(1);
  await expect(region(page, 9).locator('.dp-activity-related')).toHaveText('related #1');
  await expect(group(page, 9).getByRole('button', {name: 'Merged into #1'})).toBeVisible();

  // The view and the open group are this tab session's: a reload keeps both.
  await page.reload();
  await page.evaluate(() => { settingsData.activity_log_page_size = 50; });
  await page.locator('#sidebar .nav-item[data-view="events"]').click();
  await motionSettled(page, '#content');
  await expect(page.locator('#ev-view').getByRole('button', {name: 'By item'})).toHaveAttribute('aria-pressed', 'true');
  await page.locator('#ev-view').getByRole('button', {name: 'Everything'}).click();
  await expect(page.locator('#event-list > .dp-activity-group')).toHaveCount(0);
  await expect(page.locator('#event-list > .dp-activity-row')).toHaveCount(50);
});

test('an open group pages its whole history with Load older, and marks the events the search matches', async ({page}) => {
  const log = await open(page, {search: 'needle'});
  // Filtered: a group appears where any event matches; its count is of matches.
  await expect(group(page, 1).locator('.dp-activity-group-meta')).toContainText('matching events');
  await toggle(page, 1).click();
  const rows = region(page, 1).locator('.dp-activity-row');
  await expect(rows).toHaveCount(50);
  const older = region(page, 1).getByRole('button', {name: 'Load older'});
  await expect(older).toBeVisible();
  // Transfer 1's whole history, not only its matches, with the matches marked.
  const marked = async () => (await region(page, 1).locator('.dp-activity-row--match .dp-activity-message').allTextContents());
  expect((await marked()).length).toBeGreaterThan(0);
  expect((await marked()).every(text => text.includes('needle'))).toBe(true);
  expect(await region(page, 1).locator('.dp-activity-row:not(.dp-activity-row--match) .dp-activity-message').allTextContents()
    .then(texts => texts.every(text => !text.includes('needle')))).toBe(true);
  const total = [...Array(200).keys()].map(i => i + 1).filter(id => id === 30 || (id % 10 && id % 4 && id % 5)).length;   // transfer 1
  await older.click();
  await expect(rows).toHaveCount(100);
  await older.click();
  await expect(rows).toHaveCount(total);
  // Complete only when the server says nothing more remains.
  await expect(older).toBeHidden();
  const history = log.requests.filter(q => q.transfer === '1' && !q.search);
  expect(history.map(q => q.before || null).slice(1).every(Boolean)).toBe(true);
  expect(new Set(history.map(q => q.snapshot))).toEqual(new Set(['200']));
  const ids = (await rows.locator('.dp-activity-message').allTextContents()).map(text => Number(text.split(' ')[1]));
  expect(ids).toEqual([...ids].sort((a, b) => b - a));
  expect(new Set(ids).size).toBe(total);
  // The pager never offers Last in this view.
  await expect(page.locator('#dp-activity-page-btns [data-dp-pager="last"]')).toHaveCount(0);
});

test('Auto Refresh with a group open refetches only the first grouped page, and the group reloads only when asked', async ({page}) => {
  const log = await open(page);
  await page.evaluate(() => {
    document.documentElement.dataset.dpPulse = 'connected';
    document.dispatchEvent(new CustomEvent('downloadpulse:pulse-connected'));
  });
  await toggle(page, 2).click();
  await expect(region(page, 2).locator('.dp-activity-row')).toHaveCount(40);
  const before = log.requests.length;
  log.top = 204;     // 204 is transfer 2's, 201-203 transfer 1's
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:activity-journal-changed', {detail: {latest: 204}})));
  await settle(page);
  const since = log.requests.slice(before);
  expect(since.map(q => [q.view || 'events', q.transfer || null, q.snapshot || null])).toEqual([['grouped', null, null]]);
  await expect(page.locator('#event-list > *').first()).toHaveAttribute('data-transfer-id', '2');
  // Still open, its rows as they were (its own snapshot), saying newer events exist.
  await expect(toggle(page, 2)).toHaveAttribute('aria-expanded', 'true');
  await expect(region(page, 2).locator('.dp-activity-row')).toHaveCount(40);
  const newer = region(page, 2).getByRole('button', {name: 'Newer events'});
  await expect(newer).toBeVisible();
  await expect(region(page, 1)).toBeHidden();
  await newer.click();
  await expect(region(page, 2).locator('.dp-activity-row').first().locator('.dp-activity-message')).toHaveText(/^Event 204\b/);
  await expect(newer).toBeHidden();
  expect(log.requests.slice(before + 1).map(q => [q.transfer, q.snapshot])).toEqual([['2', '204']]);
});

for (const [width, locale] of [[320, 'en'], [780, 'en'], [390, 'ar'], [1280, 'ar']]) {
  test(`By item at ${width}px (${locale}): every control inside the list, touch targets, and the chevron reads the page's direction`, async ({page}) => {
    await page.setViewportSize({width, height: 900});
    await open(page);
    if (locale === 'ar') {
      await page.evaluate(() => window.DPI18n.setLocale('ar', {catalog: '/i18n/ar.js', dir: 'rtl'}));
      await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
      await expect(page.locator('#ev-view [data-view="grouped"]')).toHaveText('حسب العنصر');
    }
    await toggle(page, 9).click();
    await expect(region(page, 9).locator('.dp-activity-row')).toHaveCount(1);
    const box = await page.evaluate(() => {
      const list = document.getElementById('event-list'), view = document.getElementById('ev-view');
      const band = document.querySelector('#view-events .dp-activity-search-band');
      const edges = node => node.getBoundingClientRect();
      const inside = (node, host) => { const a = edges(node), b = edges(host); return a.left >= b.left - 0.5 && a.right <= b.right + 0.5; };
      const heads = [...list.querySelectorAll('.dp-activity-group-toggle, .dp-activity-group-owner')];
      return {listOverflow: list.scrollWidth - list.clientWidth, bandOverflow: band.scrollWidth - band.clientWidth,
              viewInside: inside(view, band), tabs: [...view.querySelectorAll('.dp-tab')].map(tab => edges(tab).height),
              headsInside: heads.every(node => inside(node, list)), headHeights: heads.map(node => edges(node).height),
              meta: list.querySelector('.dp-activity-group[data-transfer-id="9"] .dp-activity-group-meta').textContent};
    });
    expect(box.listOverflow).toBeLessThanOrEqual(0);
    expect(box.bandOverflow).toBeLessThanOrEqual(0);
    expect(box.viewInside && box.headsInside).toBe(true);
    expect(Math.min(...box.headHeights)).toBeGreaterThanOrEqual(44);
    if (width < 780) expect(Math.min(...box.tabs)).toBeGreaterThanOrEqual(44);
    expect(await chevron(page, 9)).toBe('down');
    expect(await chevron(page, 1)).toBe(locale === 'ar' ? 'left' : 'right');
    if (locale === 'ar') {
      expect(box.meta).toContain('حدث');
      await expect(region(page, 9).locator('.dp-activity-related')).toHaveText('مرتبط بـ #1');
    }
    await page.screenshot({path: test.info().outputPath(`by-item-${width}-${locale}.png`)});
  });
}

// E07 (1.0.15): the safe original link beneath a changed name, only on the
// events the server attributes it to (``original_resource``).
const LINK = 'https://media.example/v/clip-30';
const e07 = (id, extra) => ({id, severity: 'info', category: 'transfer', type: 'transfer.synthetic', message: `Event ${id}`,
  transfer_id: 30, related_transfer_id: null, name: 'Real Title 30', occurred_at: '2026-12-07T12:00:00Z',
  transfer_available: true, original_resource: null, ...extra});
const e07Page = items => ({items, limit: 50, snapshot: 9, has_more: false, next_before: null, more_after_next: false,
  newer_available: false, window_start: null, search: {text: 'none', pending: 0, complete: true}});

for (const [label, viewport, locale] of [['desktop', {width: 1280, height: 800}, 'en'], ['320px', {width: 320, height: 700}, 'en'],
                                         ['320px RTL', {width: 320, height: 700}, 'ar']]) {
  test(`a changed name shows its own safe link beneath it, slightly inset, and no other event does (${label})`, async ({page}) => {
    await page.setViewportSize(viewport);
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
    await page.route('**/api/events/stream', route => route.abort());
    const events = [e07(3, {message: 'Progress'}), e07(2, {message: 'Download started', original_resource: LINK}),
                    e07(1, {message: 'Route resolved', name: 'watch'})];
    await page.route('**/api/events?**', route => route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify(e07Page(events))}));
    await page.goto('/');
    if (locale !== 'en') await page.evaluate(code => window.DPI18n.setLocale(code, {catalog: `/i18n/${code}.js`, dir: 'rtl'}), locale);
    await page.evaluate(() => nav(document.querySelector('#sidebar .nav-item[data-view="events"]')));
    const rows = page.locator('#event-list .dp-activity-row');
    await expect(rows).toHaveCount(3);
    const origin = page.locator('#event-list .dp-activity-provenance');
    await expect(origin).toHaveCount(1);
    await expect(origin).toHaveText(LINK);
    await expect(origin).toHaveAttribute('data-tooltip', LINK);
    // Directly beneath that event's name line, as its secondary metadata.
    const changed = rows.nth(1);
    await expect(changed.locator('.dp-activity-provenance')).toHaveCount(1);
    const geometry = await changed.evaluate(row => {
      const name = row.querySelector('.dp-activity-transfer'), link = row.querySelector('.dp-activity-provenance');
      const n = name.getBoundingClientRect(), l = link.getBoundingClientRect(), s = getComputedStyle(link), ns = getComputedStyle(name);
      return {below: l.top >= n.bottom - 0.5, next: name.nextElementSibling === link, inset: parseFloat(s.paddingInlineStart),
              size: parseFloat(s.fontSize), nameSize: parseFloat(ns.fontSize), color: s.color, nameColor: ns.color,
              overflow: s.textOverflow, nowrap: s.whiteSpace, within: l.right <= row.getBoundingClientRect().right + 0.5
              && l.left >= row.getBoundingClientRect().left - 0.5, dir: getComputedStyle(row).direction};
    });
    expect(geometry).toMatchObject({below: true, next: true, inset: 6, overflow: 'ellipsis', nowrap: 'nowrap', within: true});
    expect(geometry.size).toBe(geometry.nameSize);
    expect(geometry.color).toBe(geometry.nameColor);
    expect(geometry.dir).toBe(locale === 'ar' ? 'rtl' : 'ltr');
    // No copy control here, and the event's own words are unchanged.
    await expect(changed.locator('button, [role="button"]').filter({hasText: /copy/i})).toHaveCount(0);
    await expect(changed.locator('.dp-activity-message')).toHaveText('Download started');
    await page.screenshot({path: test.info().outputPath(`provenance-${label.replace(/\W+/g, '-')}.png`)});
  });
}
