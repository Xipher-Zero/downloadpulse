const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');

/* DP 1.0.14 handheld shell (below 780px): one header, the page as the one
 * scrolling workspace and one themed dock, for every role. Only the shell is
 * qualified here; the pages' own handheld layouts are later work. Every
 * account on the password-auth runtime is a synthetic fixture this file
 * creates under a run-unique name; runtime facts are routed, so nothing here
 * depends on a live transfer. */

const AUTH = process.env.DP_AUTH_BASE_URL;
const ADMIN = {username: 'browser', password: 'browser-secret'};
const run = Date.now().toString(36);
const adminSession = require('./acl-admin-session');

const noFonts = page => page.route(/^https:\/\/fonts\.(googleapis|gstatic)\.com\//, route => route.abort());
const noPulse = page => page.route('**/api/events/stream', () => {});
// No sheet still closing (a page chosen while More is drawn opens once More has
// closed: DPShellSheet in app.js), then the view region's slide (DPMotion) has
// ended -- at document scope, as the page heading's companion is outside
// #content -- through the canonical settle (motion-settled.js).
const still = async page => {
  await page.waitForFunction(() => !document.querySelector('[data-dp-sheet-exit]'));
  await motionSettled(page);
};
// The dock's items, not its decorative signal field (aria-hidden).
const dock = page => page.locator('#shell-dock > :not(dp-signal-field)').evaluateAll(items => items.map(item => ({
  tag: item.localName, label: item.querySelector('.dp-shell-label')?.textContent || '', name: item.getAttribute('aria-label'),
  view: item.dataset.view || '', current: item.getAttribute('aria-current'), active: item.classList.contains('active'),
  box: (({x, width, height}) => ({x, width, height}))(item.getBoundingClientRect()),
})));
const sheetOpen = (page, id) => page.evaluate(sheet => document.getElementById(sheet)?.matches(':popover-open') || false, id);
const title = page => page.locator('#page-title').textContent();
const view = page => page.evaluate(() => [...document.querySelectorAll('.view.active')].map(node => node.id));
// The header's interactive controls as actually hit: each one's own box, and
// whether the point at its centre is that control (no other region over it).
const headerHits = (page, ids) => page.evaluate(ids => ids.filter(id => document.querySelector(id)).map(id => {
  const node = document.querySelector(id);
  const {left, top, width, height, right, bottom} = node.getBoundingClientRect();
  const hit = document.elementFromPoint(left + width / 2, top + height / 2);
  return {id, left, top, width, height, right, bottom, own: !!hit && node.contains(hit)};
}), ids);
const HEADER_CONTROLS = ['#topbar-account-button', '#theme-toggle', '#theme-picker-toggle', '#runtime-cap-toggle'];
// The header is one row: every control and the title within its box, centred on one line.
const headerRow = page => page.evaluate(() => {
  const bar = document.getElementById('topbar').getBoundingClientRect();
  const parts = ['#page-title', '#topbar-account-button', '#runtime-speed-badge', '#theme-toggle', '#theme-picker-toggle']
    .map(id => document.querySelector(id)).filter(node => node?.getClientRects().length).map(node => node.getBoundingClientRect());
  const centres = parts.map(box => box.top + box.height / 2);
  return {inside: parts.every(box => box.top >= bar.top - 0.5 && box.bottom <= bar.bottom + 0.5),
    oneLine: Math.max(...centres) - Math.min(...centres) <= 2, height: Math.round(bar.height)};
});
// A menu's panel has finished its slide (its own transition, not a sleep).
const rested = (page, sel) => page.waitForFunction(selector => document.querySelector(selector)?.getAnimations().length === 0, sel);
const shown = (page, id) => page.evaluate(sel => { const node = document.querySelector(sel); return !!node && node.getBoundingClientRect().width > 1; }, id);

/* The shell menus: each one's own box is the page between the bars (its
 * scrim), its panel clipped to it. Sampled every frame while it opens or
 * closes: the box never reaches over the header or the dock, the header and
 * the dock stay the topmost element at their own points, and the panel
 * travels along its axis. */
const MENUS = {
  theme: {open: '#theme-picker-toggle', box: '#theme-picker', panel: '#theme-picker .dp-theme-picker-panel', from: -1},
  cap: {open: '#runtime-cap-toggle', box: '#runtime-cap-menu', panel: '#runtime-cap-menu .runtime-cap-panel', from: -1},
  more: {open: '#shell-dock .dp-shell-dock-more', box: '#shell-more', panel: '#shell-more .dp-shell-sheet-panel', from: 1},
  account: {open: '#topbar-account-button', box: '#topbar-account-sheet', panel: '#topbar-account-sheet .dp-shell-sheet-panel', from: -1},
};
const sample = (page, menu) => page.evaluate(([box, panel]) => {
  window.__frames = [];
  const end = performance.now() + 700;
  const tick = () => {
    const shell = document.querySelector(box), drawn = document.querySelector(panel);
    if (shell && getComputedStyle(shell).display !== 'none') {
      const r = node => node.getBoundingClientRect();
      const bar = r(document.getElementById('topbar')), dock = r(document.getElementById('shell-dock'));
      const title = r(document.getElementById('page-title')), item = r(document.querySelector('#shell-dock > button'));
      const top = (x, y, owner) => owner.contains(document.elementFromPoint(x, y));
      const translate = new DOMMatrixReadOnly(getComputedStyle(drawn).transform).m42;
      window.__frames.push({box: [r(shell).top, r(shell).bottom], panel: [r(drawn).top, r(drawn).bottom], header: bar.bottom, dock: dock.top,
        across: [r(shell).left, r(shell).width, r(drawn).left, r(drawn).width], height: r(drawn).height, layout: getComputedStyle(shell).flexDirection,
        scrolled: shell.scrollTop,
        clip: getComputedStyle(shell).overflow, translate, opacity: getComputedStyle(drawn).opacity,
        chrome: top(title.left + 4, title.top + title.height / 2, document.getElementById('topbar'))
          && top(item.left + item.width / 2, item.top + item.height / 2, document.getElementById('shell-dock'))});
    }
    if (performance.now() < end) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}, [MENUS[menu].box, MENUS[menu].panel]);
const frames = page => page.waitForFunction(() => window.__frames && performance.now() > 0, null, {timeout: 2000})
  .then(() => page.waitForTimeout(750)).then(() => page.evaluate(() => window.__frames));
function expectBounded(list, label, {moved = true, from = -1} = {}) {
  expect(list.length, `${label}: frames sampled`).toBeGreaterThan(3);
  for (const frame of list) {
    expect(frame.box[0], `${label}: the menu reaches over the header`).toBeGreaterThanOrEqual(frame.header - 0.5);
    expect(frame.box[1], `${label}: the menu reaches over the dock`).toBeLessThanOrEqual(frame.dock + 0.5);
    expect(frame.clip, `${label}: the panel is clipped to the menu's box`).toBe('hidden');
    // The box never scrolls to the panel: it travels, it is not shown at once (iOS drew a hop).
    expect(frame.scrolled, `${label}: the menu's box scrolled`).toBe(0);
    expect(frame.chrome, `${label}: the header or the dock is covered`).toBe(true);
    // The panel keeps the menu's whole width and its place across it in every
    // frame, closing included: never narrowed to its content or moved aside.
    const [boxLeft, boxWidth, left, width] = frame.across;
    expect(Math.abs(left - boxLeft), `${label}: the panel moved aside`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(width - boxWidth), `${label}: the panel narrowed`).toBeLessThanOrEqual(0.5);
  }
  // Its height is its own throughout (not stretched to the menu's box as it closes).
  const heights = list.map(frame => Math.round(frame.height));
  expect(Math.max(...heights) - Math.min(...heights), `${label}: the panel changed height`).toBeLessThanOrEqual(1);
  if (moved) {
    // The panel travels from its bar's edge: up (header menus) or down (More) of rest, never the other way.
    const travel = list.map(frame => frame.translate).filter(value => Math.abs(value) > 1);
    expect(travel.length, `${label}: the panel slid`).toBeGreaterThan(0);
    expect(travel.every(value => Math.sign(value) === from), `${label}: the panel slides from its bar`).toBe(true);
  }
}

async function expectHeaderTargets(page, width) {
  const hits = await headerHits(page, HEADER_CONTROLS);
  for (const hit of hits) {
    expect(hit.width, `${width}px ${hit.id} width`).toBeGreaterThanOrEqual(44);
    expect(hit.height, `${width}px ${hit.id} height`).toBeGreaterThanOrEqual(44);
    expect(hit.left, `${width}px ${hit.id}`).toBeGreaterThanOrEqual(0);
    expect(hit.right, `${width}px ${hit.id}`).toBeLessThanOrEqual(width);
    expect(hit.own, `${width}px ${hit.id} is hit at its centre`).toBe(true);
  }
  for (const [i, a] of hits.entries()) for (const b of hits.slice(i + 1)) {
    expect(a.right <= b.left + 0.5 || b.right <= a.left + 0.5 || a.bottom <= b.top + 0.5 || b.bottom <= a.top + 0.5, `${a.id} / ${b.id} overlap`).toBe(true);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
  return hits;
}
// Where each click lands (its target), recorded before any handler runs.
const recordClicks = page => page.evaluate(() => {
  window.__clicks = [];
  document.addEventListener('click', event => window.__clicks.push(event.target.id || event.target.className), true);
});
const clicks = page => page.evaluate(() => window.__clicks.splice(0));

async function open(page, {width = 390, height = 844, path = '/'} = {}) {
  await noFonts(page);
  await noPulse(page);
  await page.setViewportSize({width, height});
  await page.goto(path);
  await page.waitForFunction(() => document.querySelector('#shell-dock > :not(dp-signal-field)') && window.DPTheme);
}

// The shell's one version datum at the end of the page's scroll: where its
// text is drawn against the active master surface, the workspace and the dock.
const versionAtEnd = page => page.evaluate(() => {
  const content = document.getElementById('content');
  content.scrollTop = content.scrollHeight;
  const label = document.getElementById('sidebar-version');
  const range = document.createRange();
  range.selectNodeContents(label);
  const text = range.getBoundingClientRect();
  const surface = document.querySelector('.view.active').getBoundingClientRect();
  const workspace = content.getBoundingClientRect();
  const bar = document.getElementById('shell-dock').getBoundingClientRect();
  return {
    labels: document.querySelectorAll('.dp-app-version').length, parent: label.parentElement.id, text: label.textContent,
    belowSurface: text.top >= surface.bottom - 0.5, rightAligned: Math.abs(text.right - surface.right) <= 7,
    insideWorkspace: text.top >= workspace.top && text.bottom <= workspace.bottom + 0.5,
    clearOfDock: bar.height === 0 || text.bottom <= bar.top + 0.5, atEnd: content.scrollTop + content.clientHeight >= content.scrollHeight - 1,
  };
});

test.describe('handheld shell, open runtime (every capability)', () => {
  // Over a bottom safe area (iOS: the home indicator's band) the dock keeps
  // half the reported inset below its 58px row (the trial reservation), so
  // the workspace gains the other half; the selected destination's surface
  // runs on, painted only, to the dock's lower edge in its own column. No
  // engine here reports iOS's env(), so the inset is substituted into the
  // shell stylesheet as served.
  test('the dock over a bottom safe area: half the inset reserved, the workspace gains the rest, the selected surface reaches the dock edge', async ({page}) => {
    const measure = () => page.evaluate(() => {
      const box = node => node.getBoundingClientRect();
      const bar = box(document.getElementById('shell-dock')), content = box(document.getElementById('content'));
      return {vh: innerHeight, barTop: bar.top, barHeight: bar.height, barBottom: bar.bottom, contentBottom: content.bottom, contentHeight: content.height,
        items: [...document.querySelectorAll('#shell-dock .dp-shell-dock-item')].map(item => {
          const own = box(item), parts = [...item.querySelectorAll(':scope > .icon, :scope > .dp-shell-label, :scope > .dp-shell-dock-badge:not([hidden])')].map(box);
          // The surface is turned 90deg about its centre: its drawn height is its own width.
          const surface = getComputedStyle(item, '::before'), half = parseFloat(surface.width) / 2, centre = own.top + parseFloat(surface.top);
          const below = Math.min(own.bottom + 2, bar.bottom - 0.5);
          return {view: item.dataset.view || 'more', active: item.classList.contains('active'), top: own.top, bottom: own.bottom, height: own.height,
            surface: {top: centre - half, bottom: centre + half, width: parseFloat(surface.height), opacity: +surface.opacity, events: surface.pointerEvents}, width: own.width,
            inside: parts.every(part => part.top >= own.top - 0.5 && part.bottom <= own.bottom + 0.5),
            own: document.elementFromPoint(own.left + own.width / 2, own.top + own.height / 2)?.closest('.dp-shell-dock-item') === item,
            belowIsItem: below > own.bottom && !!document.elementFromPoint(own.left + own.width / 2, below)?.closest('.dp-shell-dock-item')};
        })};
    });
    let inset = 0;
    await page.route('**/ui-shell-mobile.css*', async route => {
      const response = await route.fetch();
      const body = (await response.text()).replaceAll('env(safe-area-inset-bottom, 0px)', `${inset}px`);
      await route.fulfill({response, body});
    });
    await open(page, {width: 320, height: 844});
    for (const width of [320, 430]) {
      let free = null;
      for (inset of [0, 10, 34]) {
        await page.setViewportSize({width, height: 844});
        // A fresh load at the Dashboard's address (a reload would reopen the
        // Stats page the last pass chose: each page has its own address).
        await page.goto('/');
        await page.waitForFunction(() => document.querySelector('#shell-dock > :not(dp-signal-field)') && window.DPTheme);
        for (const view of ['dashboard', 'stats']) {
          if (view === 'stats') { await page.locator('#shell-dock .dp-shell-dock-item[data-view="stats"]').click(); await still(page); }
          const m = await measure();
          expect(m.barBottom).toBeCloseTo(m.vh, 1);                        // the dock still reaches the bottom edge
          expect(m.barHeight).toBeCloseTo(58 + 1 + inset / 2, 1);          // half the inset reserved below the row
          expect(m.contentBottom).toBeCloseTo(m.barTop, 1);                // the workspace ends at the dock's edge
          if (inset === 0) free = m.contentHeight;
          expect(m.contentHeight).toBeCloseTo(free - inset / 2, 1);        // and gains what the dock does not reserve
          expect(m.items).toHaveLength(5);
          expect(m.items.filter(item => item.active).map(item => item.view)).toEqual([view]);
          for (const item of m.items) {
            expect(item.height).toBeCloseTo(58, 1);                        // the hit rectangle is the 58px row
            expect(item.bottom).toBeCloseTo(m.vh - inset / 2, 1);
            expect(item.inside).toBe(true);
            expect(item.own).toBe(true);
            expect(item.belowIsItem).toBe(false);                          // the reservation below is no button's
            expect(item.surface.events).toBe('none');
            expect(item.surface.top).toBeCloseTo(item.top, 1);             // from the row's top edge, under the rail,
            expect(item.surface.bottom).toBeCloseTo(m.barBottom, 1);       // to the dock's lower edge,
            expect(item.width - item.surface.width).toBeGreaterThanOrEqual(-0.5); // in its own column (its content box)
            expect(item.width - item.surface.width).toBeLessThanOrEqual(2.5);
            expect(item.surface.opacity).toBe(item.active ? 1 : 0);        // drawn for the selected destination only
          }
        }
      }
    }
  });

  test('the dock: five positions, Dashboard in the middle, More holding Activity Log and Help, following the active page', async ({page}) => {
    await open(page, {width: 320, height: 760});
    let items = await dock(page);
    expect(items.map(item => item.label)).toEqual(['Downloads', 'Stats', 'Dashboard', 'Settings', 'More']);
    expect(items.map(item => item.tag)).toEqual(Array(5).fill('button'));
    expect(items[1].name).toBe('Statistics');                         // the short label keeps the whole name
    expect(items[2].box.x + items[2].box.width / 2).toBeCloseTo(160, 0);
    for (const item of items) {
      expect(item.box.height).toBeGreaterThanOrEqual(48);
      expect(item.box.width).toBeGreaterThanOrEqual(60);
    }
    // Every label is drawn whole at 320px.
    expect(await page.locator('#shell-dock .dp-shell-label').evaluateAll(labels => labels.filter(l => l.scrollWidth > l.clientWidth + 0.5).length)).toBe(0);
    expect(items.filter(item => item.current === 'page').map(item => item.view)).toEqual(['dashboard']);
    await expect(page.locator('#sidebar')).toBeHidden();
    await expect(page.locator('#mobile-menu-btn, #mobile-overlay')).toHaveCount(0);

    // Each direct destination: its page, its title, its button current.
    for (const [label, id, heading] of [['Downloads', 'view-torrents', 'Downloads'], ['Stats', 'view-stats', 'Statistics'],
      ['Settings', 'view-settings', 'Settings'], ['Dashboard', 'view-dashboard', 'Dashboard']]) {
      await page.locator('#shell-dock .dp-shell-dock-item', {hasText: label}).click();
      await still(page);
      expect(await view(page)).toEqual([id]);
      expect(await title(page)).toBe(heading);
      items = await dock(page);
      expect(items.filter(item => item.current === 'page').map(item => item.label)).toEqual([label]);
    }

    // More is an action, not a page: opening and closing it changes nothing.
    const more = page.locator('#shell-dock .dp-shell-dock-more');
    await more.click();
    expect(await sheetOpen(page, 'shell-more')).toBe(true);
    expect(await page.locator('#shell-more .dp-shell-sheet-item').evaluateAll(rows => rows.map(row => row.textContent.trim())))
      .toEqual(['Activity Log', 'Help & License']);
    expect(await page.evaluate(() => document.activeElement.closest('#shell-more') !== null)).toBe(true);
    // A press on the scrim -- here over the page's first card -- closes the sheet and reaches nothing beneath.
    await recordClicks(page);
    await page.mouse.click(96, 200);
    expect(await clicks(page)).toEqual(['shell-more']);
    await expect.poll(() => sheetOpen(page, 'shell-more')).toBe(false);
    expect(await view(page)).toEqual(['view-dashboard']);
    await expect(more).toBeFocused();
    await page.keyboard.press('Enter');
    expect(await sheetOpen(page, 'shell-more')).toBe(true);
    await page.keyboard.press('Escape');
    await expect.poll(() => sheetOpen(page, 'shell-more')).toBe(false);
    expect(await view(page)).toEqual(['view-dashboard']);

    for (const [label, id] of [['Activity Log', 'view-events'], ['Help & License', 'view-help']]) {
      await more.click();
      await page.locator('#shell-more .dp-shell-sheet-item', {hasText: label}).click();
      await still(page);
      await expect.poll(() => sheetOpen(page, 'shell-more')).toBe(false);
      expect(await view(page)).toEqual([id]);
      expect(await title(page)).toBe(label);
      expect(await more.evaluate(node => [node.classList.contains('active'), node.getAttribute('aria-label')]))
        .toEqual([true, `More, current page: ${label}`]);
      items = await dock(page);
      expect(items.filter(item => item.current === 'page')).toEqual([]);
    }
    // Help opens on Quick Start, as from the sidebar.
    await expect(page.locator('#view-help [role="tab"][aria-selected="true"]:not(.dp-motion-still *)')).toHaveText(/Quick Start/);
  });

  test('a dock choice slides the page across by dock order; the Downloads count is the sidebar badge value', async ({page}) => {
    await page.route('**/api/stats', async route => {
      const response = await route.fetch();
      const body = await response.json();
      body.by_status = {...(body.by_status || {}), downloading: 2, queued: 1, input_required: 1, error: 3};
      await route.fulfill({response, json: body});
    });
    await open(page, {width: 390, height: 844});
    await expect(page.locator('#shell-dock [data-dock-badge]')).toHaveText('4');
    expect(await page.locator('#nb-active').textContent()).toBe('4');
    await page.evaluate(() => {
      window.__slides = [];
      const slide = window.DPMotion.slide;
      // Observation only: the arguments each slide is made with.
      window.DPMotion = {...window.DPMotion, slide: (spec, commit) => { window.__slides.push({axis: spec.axis, direction: spec.direction, distance: spec.distance}); return slide(spec, commit); }};
    });
    await page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Downloads'}).click();
    await still(page);
    await page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Settings'}).click();
    await still(page);
    expect(await page.evaluate(() => window.__slides)).toEqual([{axis: 'x', direction: -1, distance: 2}, {axis: 'x', direction: 1, distance: 3}]);
  });

  // The dock is live before every page owner has run (deferred scripts run in
  // order; a press can arrive between them). Held here: Settings' owner, so the
  // press is certain to come before it. The page is shown and named at once,
  // nothing throws, and Settings loads once its owner has arrived (CI
  // 2026-12-17: ReferenceError loadSettings, the heading left unpublished).
  test('a dock choice made before the page owners have loaded shows and names the page at once, and the page loads once they have', async ({page}) => {
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let release;
    const held = new Promise(resolve => { release = resolve; });
    await page.route(/\/ui-settings-page\.js(\?|$)/, async route => { await held; await route.continue(); });
    await noFonts(page);
    await noPulse(page);
    await page.setViewportSize({width: 390, height: 844});
    await page.goto('/', {waitUntil: 'commit'});
    await page.waitForFunction(() => document.querySelector('#shell-dock .dp-shell-dock-item[data-view="settings"]'));
    // The press comes in the gap: the document is parsed and the deferred
    // scripts are running ("interactive"), the shell is live, Settings' owner is not.
    expect(await page.evaluate(() => [document.readyState, typeof window.loadSettings])).toEqual(['interactive', 'undefined']);
    await page.locator('#shell-dock .dp-shell-dock-item[data-view="settings"]').click();
    await expect(page.locator('#page-title')).toHaveText('Settings');
    await expect(page.locator('#view-settings')).toHaveClass(/\bactive\b/);
    expect(errors).toEqual([]);
    release();
    // Its owner arrived: the page's own entry work has run.
    await expect(page.locator('#view-settings .dp-settings-tabs')).toBeVisible();
    await still(page);
    await expect(page.locator('#page-title')).toHaveText('Settings');
    expect(errors).toEqual([]);
  });

  // The same gap from the desktop sidebar, for a page whose owner keeps state of
  // its own: the Activity Log, chosen before its owner has run, is named at once
  // and, once it has, loads with the session's Auto Refresh choice (on) in force.
  // Loaded means the journal's answer is on screen: its one row, or, for an
  // empty journal, the empty state. The shell's "Loading…" (in the markup before
  // any request), a placeholder or a load failure is neither.
  for (const {name, items, shown} of [
    {name: 'one event', items: [{id: 7, severity: 'info', category: 'transfer', type: 'transfer.synthetic',
                                 message: 'Early press event', transfer_id: 7, occurred_at: '2026-12-17T12:00:00Z'}],
     shown: {rows: ['Early press event'], empty: null}},
    {name: 'no events', items: [], shown: {rows: [], empty: 'No events recorded yet.'}},
  ]) {
    test(`the Activity Log chosen from the sidebar before its owner has loaded is named at once and loads following the journal (${name})`, async ({page}) => {
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      let release;
      const held = new Promise(resolve => { release = resolve; });
      await page.route(/\/ui-activity-log-runtime\.js(\?|$)/, async route => { await held; await route.continue(); });
      await noFonts(page);
      await noPulse(page);
      const answered = [];
      await page.route('**/api/events?**', route => {
        answered.push(route.request().url());
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
          items, limit: 50, snapshot: items.length ? items[0].id : 0, has_more: false, next_before: null,
          more_after_next: false, newer_available: false, window_start: null,
          search: {text: 'none', pending: 0, complete: true}})});
      });
      await page.setViewportSize({width: 1280, height: 900});
      await page.goto('/', {waitUntil: 'commit'});
      await page.waitForFunction(() => document.querySelector('#shell-dock .dp-shell-dock-item'));
      expect(await page.evaluate(() => [document.readyState, typeof window.DPActivityLog])).toEqual(['interactive', 'undefined']);
      await page.locator('#sidebar .nav-item[data-view="events"]').click();
      await expect(page.locator('#page-title')).toHaveText('Activity Log');
      await expect(page.locator('#view-events')).toHaveClass(/\bactive\b/);
      expect(errors).toEqual([]);
      release();
      const list = page.locator('#event-list');
      await expect(list.locator('.dp-activity-row .dp-activity-message')).toHaveText(shown.rows);
      if (shown.empty === null) await expect(list.locator(':scope > .empty')).toHaveCount(0);
      else await expect(list.locator(':scope > .empty')).toHaveText([shown.empty]);
      await expect(list.locator('.dp-activity-placeholder')).toHaveCount(0);
      await expect(list).not.toHaveAttribute('aria-busy', 'true');
      expect(answered.length).toBeGreaterThan(0);
      await expect(page.locator('#ev-live')).toBeChecked();
      expect(errors).toEqual([]);
    });
  }

  test('the header: the page title, the live speed from the runtime fact, active/max and the cap; no Pause controls', async ({page}) => {
    let live = 5 * 1048576;
    await page.route('**/api/execution/throughput', route => route.fulfill({json: {download_bytes_per_second: live,
      max_download_bytes_per_second: 0, sustained_peak_bytes_per_second: live}}));
    await page.route('**/api/execution/runtime-status', route => route.fulfill({json: {active_execution_slots: 2}}));
    await open(page, {width: 320, height: 760});
    await expect(page.locator('#runtime-badge-speed')).toHaveText(/^5(\.0+)? MB\/s$/);
    live = 2 * 1048576;
    await expect(page.locator('#runtime-badge-speed')).toHaveText(/^2(\.0+)? MB\/s$/);
    await expect(page.locator('#runtime-badge-active')).toHaveText('2');
    await expect(page.locator('#runtime-badge-max')).not.toHaveText('');
    for (const id of ['#runtime-speed-badge', '#runtime-cap-toggle', '#theme-toggle', '#theme-picker-toggle', '#page-title']) {
      await expect(page.locator(id), id).toBeVisible();
    }
    for (const id of ['#topbar-actions', '#btn-pause-all', '#btn-resume-all', '#btn-resume-paused', '#page-subtitle']) {
      await expect(page.locator(id), id).toBeHidden();
    }
    // Every control within the header and the window, none over another.
    const boxes = await page.evaluate(() => ['#topbar-account-button', '#page-title', '#runtime-speed-badge', '#theme-toggle', '#theme-picker-toggle']
      .map(id => (({left, right, top, bottom}) => ({id, left, right, top, bottom}))(document.querySelector(id).getBoundingClientRect())));
    const header = await page.locator('#topbar').boundingBox();
    for (const box of boxes) {
      expect(box.left, box.id).toBeGreaterThanOrEqual(0);
      expect(box.right, box.id).toBeLessThanOrEqual(320);
      expect(box.bottom, box.id).toBeLessThanOrEqual(header.y + header.height);
    }
    for (const [i, a] of boxes.entries()) for (const b of boxes.slice(i + 1)) {
      expect(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top, `${a.id} / ${b.id}`).toBe(true);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    // One header row at every handheld width, every control a whole 44 x 44 px
    // target; the speed reading gives way in its stages, the live speed never.
    await page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Downloads'}).click();
    await still(page);
    for (const width of [320, 375, 390, 430, 447, 448, 494, 495, 565, 566, 599, 600, 779]) {
      await page.setViewportSize({width, height: 760});
      expect(await headerRow(page), `${width}px`).toEqual({inside: true, oneLine: true, height: 61});
      // The open runtime's default Admin keeps its account button at the header's start (one press: My Account).
      expect((await expectHeaderTargets(page, width)).map(hit => hit.id)).toEqual(['#topbar-account-button', '#theme-toggle', '#theme-picker-toggle', '#runtime-cap-toggle']);
      expect(await page.locator('#page-title').evaluate(node => node.scrollWidth <= node.clientWidth + 0.5), `${width}px: Downloads whole`).toBe(true);
      expect(await shown(page, '#runtime-badge-speed'), `${width}px: the live speed`).toBe(true);
    }
    // The cap's value, drawn or not, is the selector's accessible name.
    await expect(page.locator('#runtime-cap-toggle')).toHaveAccessibleName(/Unlimited|MB\/s/);
    await page.setViewportSize({width: 320, height: 760});
    // Every page title: its short name drawn where it has one, its whole name the heading's.
    for (const [label, whole, drawn] of [['Downloads', 'Downloads', 'Downloads'], ['Stats', 'Statistics', 'Stats'],
      ['Settings', 'Settings', 'Settings'], ['Dashboard', 'Dashboard', 'Dashboard']]) {
      await page.locator('#shell-dock .dp-shell-dock-item', {hasText: label}).click();
      await still(page);
      await expect(page.getByRole('heading', {level: 1})).toHaveAccessibleName(whole);
      expect(await page.locator('#page-title').evaluate(node => node.dataset.short || node.textContent)).toBe(drawn);
    }
    for (const [label, whole, drawn] of [['Activity Log', 'Activity Log', 'Activity'], ['Help & License', 'Help & License', 'Help']]) {
      await page.locator('#shell-dock .dp-shell-dock-more').click();
      await page.locator('#shell-more .dp-shell-sheet-item', {hasText: label}).click();
      await still(page);
      await expect(page.getByRole('heading', {level: 1})).toHaveAccessibleName(whole);
      expect(await page.locator('#page-title').evaluate(node => getComputedStyle(node, '::before').content)).toContain(`"${drawn}"`);
      expect(await headerRow(page)).toEqual({inside: true, oneLine: true, height: 61});
    }
  });

  test('the speed-cap sheet: over the page and the dock, inside the window, dismissed without reaching the page; presets, custom and refusals use the existing action', async ({page}) => {
    let cap = 0;
    await page.route('**/api/execution/throughput', route => route.fulfill({json: {download_bytes_per_second: 0,
      max_download_bytes_per_second: cap, sustained_peak_bytes_per_second: 0}}));
    const writes = [];
    await page.route('**/api/execution/runtime-limits', async route => {
      const body = route.request().postDataJSON();
      writes.push(body.max_download_bytes_per_second);
      if (body.max_download_bytes_per_second === 1048576) {
        await route.fulfill({status: 400, json: {detail: 'The speed limit was refused.'}});
        return;
      }
      cap = body.max_download_bytes_per_second;
      await route.fulfill({json: {ok: true, configured: {max_download_bytes_per_second: cap}}});
    });
    await open(page, {width: 320, height: 640});
    const menu = page.locator('#runtime-cap-menu');
    await page.locator('#runtime-cap-toggle').click();
    await expect(menu).toBeVisible();
    const box = await menu.boundingBox();
    const bars = await page.evaluate(() => [document.getElementById('topbar').getBoundingClientRect().bottom,
      document.getElementById('shell-dock').getBoundingClientRect().top]);
    expect([box.x, box.width]).toEqual([0, 320]);
    expect([box.y, box.y + box.height]).toEqual(bars);
    // The dock is never covered: its own button is the topmost element there.
    expect(await page.evaluate(() => document.elementFromPoint(160, 630)?.closest('#shell-dock') !== null)).toBe(true);
    // The panel is opaque: its own surface, not the page, behind the choices.
    expect(await page.locator('#runtime-cap-menu .runtime-cap-panel').evaluate(node => getComputedStyle(node).backgroundImage)).toContain('linear-gradient');
    await expect(page.locator('#runtime-cap-menu [data-cap-bps].active')).toBeFocused();
    await rested(page, '#runtime-cap-menu .runtime-cap-panel');
    // A press on the scrim below the panel closes it and reaches nothing beneath (here the page).
    const panel = await page.locator('#runtime-cap-menu .runtime-cap-panel').boundingBox();
    await recordClicks(page);
    await page.mouse.click(96, panel.y + panel.height + 20);
    expect(await clicks(page)).toEqual(['runtime-cap-menu']);
    await expect(menu).toBeHidden();
    expect(await view(page)).toEqual(['view-dashboard']);
    await page.locator('#runtime-cap-toggle').click();
    await page.keyboard.press('Escape');
    await expect(menu).toBeHidden();
    await expect(page.locator('#runtime-cap-toggle')).toBeFocused();

    // A refusal says why and keeps the sheet; a preset applies and closes it.
    await page.locator('#runtime-cap-toggle').click();
    await page.locator('#runtime-cap-menu [data-cap-bps="1048576"]').click();
    await expect(page.locator('#toasts')).toContainText('The speed limit was refused.');
    await expect(menu).toBeVisible();
    await page.locator('#runtime-cap-menu [data-cap-bps="10485760"]').click();
    await expect(menu).toBeHidden();
    await expect(page.locator('#runtime-badge-limit')).toHaveText(/^10(\.0+)? MB\/s$/);
    // Custom: an invalid value is refused locally; a valid one is sent.
    await page.locator('#runtime-cap-toggle').click();
    await page.locator('#runtime-cap-custom-mbps').fill('-1');
    await page.locator('#runtime-cap-menu .runtime-cap-custom .btn').click();
    await expect(page.locator('#toasts')).toContainText('Enter a speed cap of 0 MB/s or greater');
    await page.locator('#runtime-cap-custom-mbps').fill('2.5');
    await page.locator('#runtime-cap-menu .runtime-cap-custom .btn').click();
    await expect(menu).toBeHidden();
    expect(writes).toEqual([1048576, 10485760, Math.round(2.5 * 1048576)]);
  });

  test.describe('touch', () => {
    test.use({hasTouch: true});
    test('the theme control: a tap toggles once, a long press opens the palettes without toggling, the chevron opens the same sheet', async ({page}) => {
      await open(page, {width: 390, height: 844});
      const light = () => page.evaluate(() => document.body.classList.contains('light'));
      const before = await light();
      const toggle = await page.locator('#theme-toggle').boundingBox();
      const at = {x: toggle.x + toggle.width / 2, y: toggle.y + toggle.height / 2};
      await page.touchscreen.tap(at.x, at.y);
      expect(await light()).toBe(!before);
      expect(await sheetOpen(page, 'theme-picker')).toBe(false);
      await page.touchscreen.tap(at.x, at.y);
      expect(await light()).toBe(before);

      // Held: the toggle shows it is armed, and the lift opens the sheet; the mode never changes.
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x: at.x, y: at.y}]});
      await expect(page.locator('#theme-toggle')).toHaveAttribute('data-theme-hold', 'armed');
      expect(await sheetOpen(page, 'theme-picker')).toBe(false);
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
      await page.evaluate(() => new Promise(requestAnimationFrame));
      expect(await sheetOpen(page, 'theme-picker')).toBe(true);
      expect(await light()).toBe(before);
      const mode = before ? 'Light' : 'Dark';
      await expect(page.locator('#theme-picker-title')).toHaveText(`${mode} themes`);
      const bars = await page.evaluate(() => [document.getElementById('topbar').getBoundingClientRect().bottom,
        document.getElementById('shell-dock').getBoundingClientRect().top]);
      await rested(page, '#theme-picker .dp-theme-picker-panel');
      const sheet = await page.locator('#theme-picker .dp-theme-picker-panel').boundingBox();
      expect(sheet.y).toBeGreaterThanOrEqual(bars[0] - 0.5);
      expect(sheet.y + sheet.height).toBeLessThanOrEqual(bars[1] + 0.5);
      await expect(page.locator('#theme-picker [aria-checked="true"]')).toBeFocused();
      // The scrim: a tap below the panel closes it and reaches nothing beneath.
      await page.touchscreen.tap(195, sheet.y + sheet.height + 20);
      await expect.poll(() => sheetOpen(page, 'theme-picker')).toBe(false);
      expect(await light()).toBe(before);
      // The header stays usable over an open menu: the mode toggle tapped while it
      // is open (after a long press it is the menu's opener) closes it and changes the mode once.
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x: at.x, y: at.y}]});
      await expect(page.locator('#theme-toggle')).toHaveAttribute('data-theme-hold', 'armed');
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
      await expect.poll(() => sheetOpen(page, 'theme-picker')).toBe(true);
      await page.touchscreen.tap(at.x, at.y);
      await expect.poll(() => sheetOpen(page, 'theme-picker')).toBe(false);
      expect(await light()).toBe(!before);
      await page.touchscreen.tap(at.x, at.y);
      expect(await light()).toBe(before);

      // Moving off the toggle cancels a press: no sheet, no toggle.
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x: at.x, y: at.y}]});
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchMove', touchPoints: [{x: at.x - 40, y: at.y + 40}]});
      await page.waitForTimeout(700);                                  // past the 480 ms hold
      await expect(page.locator('#theme-toggle')).not.toHaveAttribute('data-theme-hold', /./);
      await cdp.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
      expect(await sheetOpen(page, 'theme-picker')).toBe(false);
      expect(await light()).toBe(before);

      // The chevron: its own target, the same sheet; a choice applies to this mode only.
      const chevron = await page.locator('#theme-picker-toggle').boundingBox();
      expect(chevron.x).toBeGreaterThanOrEqual(toggle.x + toggle.width - 0.5);
      expect(chevron.height).toBeGreaterThanOrEqual(44);
      expect(chevron.width).toBeGreaterThanOrEqual(44);
      await page.touchscreen.tap(chevron.x + chevron.width / 2, chevron.y + chevron.height / 2);
      expect(await sheetOpen(page, 'theme-picker')).toBe(true);
      const other = before ? 'catppuccin-latte' : 'dracula';
      await page.locator(`#theme-picker [data-palette="${other}"]`).tap();
      await expect.poll(() => sheetOpen(page, 'theme-picker')).toBe(false);
      expect(await page.evaluate(() => [document.body.getAttribute('data-dp-palette'), document.body.classList.contains('light')]))
        .toEqual([other, before]);
      await expect(page.locator('#theme-picker-toggle')).toBeFocused();
    });
  });

  test('the dock and sheets carry the sidebar theme tokens in dark, light and an alternative palette', async ({page}) => {
    await open(page, {width: 390, height: 844});
    for (const [light, palette] of [[false, null], [true, null], [false, 'dracula'], [true, 'catppuccin-latte']]) {
      await page.evaluate(([light, palette]) => {
        window.DPTheme.setMode(light);
        if (palette) window.DPTheme.choose(palette);
        document.dispatchEvent(new CustomEvent('downloadpulse:theme-changed', {detail: {light}}));
      }, [light, palette]);
      const facts = await page.evaluate(() => {
        const probe = document.createElement('div');
        document.body.append(probe);
        const resolve = (property, value) => { probe.removeAttribute('style'); probe.style[property] = value; return getComputedStyle(probe)[property]; };
        const active = document.querySelector('#shell-dock .dp-shell-dock-item.active');
        const idle = document.querySelector('#shell-dock .dp-shell-dock-item:not(.active)');
        const bar = document.getElementById('shell-dock');
        const facts = {
          surface: getComputedStyle(bar).backgroundImage === resolve('backgroundImage', 'var(--dp-chrome-sidebar-surface)')
            || getComputedStyle(bar).backgroundColor === resolve('backgroundColor', 'var(--dp-chrome-sidebar-surface)'),
          rail: getComputedStyle(active, '::after').backgroundImage === resolve('backgroundImage', 'var(--dp-chrome-nav-rail)'),
          activeSurface: getComputedStyle(active, '::before').backgroundImage === resolve('backgroundImage', 'var(--dp-chrome-nav-active-surface)'),
          icon: getComputedStyle(active.querySelector('.icon')).color === resolve('color', 'var(--dp-chrome-nav-icon-active)'),
          idle: getComputedStyle(idle).color === resolve('color', 'var(--dp-chrome-nav-text)'),
          distinct: getComputedStyle(active).color !== getComputedStyle(idle).color,
          weight: [getComputedStyle(active).fontWeight, getComputedStyle(idle).fontWeight],
          // The selected button's rail runs its whole width, edge to edge.
          railSpan: Math.abs(parseFloat(getComputedStyle(active, '::after').width) - active.getBoundingClientRect().width) <= 0.5,
        };
        probe.remove();
        return facts;
      });
      expect(facts, `${light ? 'light' : 'dark'} ${palette || 'native'}`).toEqual({surface: true, rail: true, activeSurface: true,
        icon: true, idle: true, distinct: true, weight: ['650', '500'], railSpan: true});
      await page.screenshot({path: `test-results/checkpoint-mobile-dock-${light ? 'light' : 'dark'}-${palette || 'native'}.png`,
        clip: {x: 0, y: 844 - 120, width: 390, height: 120}});
    }
  });

  test('every shell menu opens from its own bar into the page between them, frame by frame, in dark and light, and never covers the header or the dock', async ({page}) => {
    test.setTimeout(90_000);
    await open(page, {width: 320, height: 700});
    for (const width of [320, 390, 600, 779]) {
      await page.setViewportSize({width, height: 700});
      for (const light of [false, true]) {
        await page.evaluate(light => { window.DPTheme.setMode(light); document.dispatchEvent(new CustomEvent('downloadpulse:theme-changed', {detail: {light}})); }, light);
        for (const menu of ['theme', 'cap', 'more']) {
          const label = `${width}px ${light ? 'light' : 'dark'} ${menu}`;
          await sample(page, menu);
          await page.locator(MENUS[menu].open).click();
          expectBounded(await frames(page), `${label} opening`, {from: MENUS[menu].from});
          await sample(page, menu);
          await page.keyboard.press('Escape');
          expectBounded(await frames(page), `${label} closing`, {from: MENUS[menu].from});
          expect(await page.evaluate(sel => getComputedStyle(document.querySelector(sel)).display, MENUS[menu].box), `${label} gone`).toBe('none');
          await expect(page.locator(MENUS[menu].open)).toBeFocused();
        }
      }
      await page.screenshot({path: `test-results/checkpoint-mobile-menus-${width}.png`});
    }
    // Reopened while it is still closing, and closed again: the same bounds and width in every frame.
    await page.setViewportSize({width: 390, height: 700});
    for (const menu of ['theme', 'more']) {
      await page.locator(MENUS[menu].open).click();
      await rested(page, MENUS[menu].panel);
      await sample(page, menu);
      await page.keyboard.press('Escape');
      await page.waitForFunction(sel => document.querySelector(sel).getAnimations().length > 0, MENUS[menu].panel);
      await page.locator(MENUS[menu].open).click();
      await rested(page, MENUS[menu].panel);
      await page.keyboard.press('Escape');
      expectBounded(await frames(page), `${menu} reopened while closing`, {moved: false});
      expect(await page.evaluate(sel => getComputedStyle(document.querySelector(sel)).display, MENUS[menu].box)).toBe('none');
    }
  });

  test('reduced motion: every shell menu opens and closes at once, in the same bounds', async ({page}) => {
    await page.emulateMedia({reducedMotion: 'reduce'});
    await open(page, {width: 390, height: 700});
    for (const menu of ['theme', 'cap', 'more']) {
      await sample(page, menu);
      await page.locator(MENUS[menu].open).click();
      const opened = await frames(page);
      expectBounded(opened, `${menu} opening`, {moved: false});
      expect(opened.every(frame => Math.abs(frame.translate) <= 0.5), `${menu}: no travel`).toBe(true);
      await page.keyboard.press('Escape');
      expect(await page.evaluate(sel => getComputedStyle(document.querySelector(sel)).display, MENUS[menu].box)).toBe('none');
    }
  });

  test('a sheet panel is placed against its own bar by itself, whatever the sheet layout in the frame it opens in (iOS drew More from the middle)', async ({page}) => {
    await open(page, {width: 390, height: 760});
    // The sheet laid out as a plain block, as an engine may draw it before its own layout applies.
    await page.addStyleTag({content: '.dp-shell-sheet:popover-open { display: block; }'});
    await page.emulateMedia({reducedMotion: 'reduce'});
    await page.locator('#shell-dock .dp-shell-dock-more').click();
    const facts = await page.evaluate(() => {
      const box = document.getElementById('shell-more').getBoundingClientRect();
      const panel = document.querySelector('#shell-more .dp-shell-sheet-panel').getBoundingClientRect();
      return {bottom: Math.round(box.bottom - panel.bottom), width: Math.round(box.width - panel.width)};
    });
    expect(facts, 'More rests on the dock edge').toEqual({bottom: 0, width: 0});
    await page.keyboard.press('Escape');
  });

  test('one shell menu at a time: another bar control switches to its menu, a dock choice closes More and navigates, quick repeats settle, no press reaches the page', async ({page}) => {
    await open(page, {width: 390, height: 760});
    const state = () => page.evaluate(() => ({theme: document.getElementById('theme-picker').matches(':popover-open'),
      cap: !document.getElementById('runtime-cap-menu').hidden, more: document.getElementById('shell-more').matches(':popover-open')}));
    await recordClicks(page);
    await page.locator('#theme-picker-toggle').click();
    await page.locator('#runtime-cap-toggle').click();
    await expect.poll(state).toEqual({theme: false, cap: true, more: false});
    await page.locator('#shell-dock .dp-shell-dock-more').click();
    await expect.poll(state).toEqual({theme: false, cap: false, more: true});
    await page.locator('#theme-picker-toggle').click();
    await expect.poll(state).toEqual({theme: true, cap: false, more: false});
    // The open menu's own control closes it.
    await page.locator('#theme-picker-toggle').click();
    await expect.poll(state).toEqual({theme: false, cap: false, more: false});
    // A dock destination while More is open: More closes and the page opens.
    await page.locator('#shell-dock .dp-shell-dock-more').click();
    await page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Stats'}).click();
    await still(page);
    await expect.poll(state).toEqual({theme: false, cap: false, more: false});
    expect(await view(page)).toEqual(['view-stats']);
    // Quick repeats end in one coherent state: open, then closed, nothing left over.
    for (let i = 0; i < 5; i += 1) await page.locator('#runtime-cap-toggle').click();
    await expect.poll(state).toEqual({theme: false, cap: true, more: false});
    await page.locator('#runtime-cap-toggle').click();
    await page.waitForFunction(() => getComputedStyle(document.getElementById('runtime-cap-menu')).display === 'none');
    expect(await page.evaluate(() => getComputedStyle(document.getElementById('runtime-cap-menu')).display)).toBe('none');
    expect((await clicks(page)).filter(target => typeof target === 'string' && /view-|card|dash/.test(target))).toEqual([]);
  });

  test('the dock carries the sidebar signal artwork once, faint, behind its buttons, taking no input and changing nothing', async ({page}) => {
    await open(page, {width: 390, height: 844});
    for (const [light, palette] of [[false, null], [true, null], [false, 'synthwave-84'], [true, 'gruvbox-light']]) {
      await page.evaluate(([light, palette]) => {
        window.DPTheme.setMode(light);
        if (palette) window.DPTheme.choose(palette);
        document.dispatchEvent(new CustomEvent('downloadpulse:theme-changed', {detail: {light}}));
      }, [light, palette]);
      const art = await page.locator('#shell-dock').evaluate(dock => {
        // The field is the artwork drawn inline (<dp-signal-field>), the dock's
        // only one, so the palette in force colours it.
        const host = dock.querySelector(':scope > .dp-signal-field');
        const field = getComputedStyle(host);
        const drawn = host.querySelector('svg').getBoundingClientRect(), own = host.getBoundingClientRect();
        const box = dock.getBoundingClientRect();
        const buttons = [...dock.querySelectorAll('button')];
        const turn = new DOMMatrixReadOnly(field.transform);
        const tone = name => getComputedStyle(host.querySelector(`stop.dp-signal-${name}`)).stopColor;
        const accent = name => { const probe = document.createElement('i'); probe.style.color = `var(--dp-accent-${name})`; document.body.append(probe);
          const value = getComputedStyle(probe).color; probe.remove(); return value; };
        return {image: dock.querySelectorAll('dp-signal-field').length, size: `${Math.round(drawn.width / own.width * 100)}% ${Math.round(drawn.height / own.height * 100)}%`,
          tones: [tone('purple'), tone('blue-bright')], accents: [accent('purple'), accent('blue-bright')],
          ratio: Math.round(parseFloat(field.width) / parseFloat(field.height) * 1000) / 1000,
          degrees: Math.round(Math.atan2(turn.b, turn.a) * 180 / Math.PI),
          covers: parseFloat(field.width) >= Math.min(box.width * 1.12, 440) - 0.5 && parseFloat(field.width) <= 440.5,
          events: field.pointerEvents, z: field.zIndex, opacity: Number(field.opacity), animation: field.animationName,
          height: Math.round(box.height), hits: buttons.every(b => { const r = b.getBoundingClientRect(); return b.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)); }),
          sidebar: document.querySelectorAll('#sidebar > dp-signal-field').length === 1};
      });
      expect(art, `${light ? 'light' : 'dark'} ${palette || 'native'}`).toMatchObject({image: 1, size: '100% 100%', ratio: Math.round(320 / 300 * 1000) / 1000, degrees: 15, covers: true, events: 'none', z: '-2',
        animation: 'none', height: 59, hits: true, sidebar: true});
      expect(art.opacity).toBeLessThanOrEqual(light ? 0.13 : 0.22);   // faint: the artwork's own thin, translucent lines at about a third
      // Natively the artwork's own purple and bright blue; in a palette, its accents.
      expect(art.tones).toEqual(palette ? art.accents : ['rgb(139, 92, 246)', 'rgb(79, 140, 255)']);
      await page.screenshot({path: `test-results/checkpoint-mobile-dock-wave-${light ? 'light' : 'dark'}-${palette || 'native'}.png`,
        clip: {x: 0, y: 844 - 90, width: 390, height: 90}});
    }
  });

  test('narrowing, the header gives way in one order -- active/max, the title artwork, the cap value, the one-line speed -- and nothing it gave up returns', async ({page}) => {
    test.setTimeout(90_000);
    await page.route('**/api/execution/throughput', route => route.fulfill({json: {download_bytes_per_second: 999.9 * 1048576,
      max_download_bytes_per_second: 104857600, sustained_peak_bytes_per_second: 0}}));
    await page.route('**/api/execution/runtime-status', route => route.fulfill({json: {active_execution_slots: 12}}));
    await open(page, {width: 779, height: 760});
    await expect(page.locator('#runtime-badge-active')).toHaveText('12');
    // What the row shows, read from the rendered page.
    const state = () => page.evaluate(() => {
      const title = document.getElementById('page-title');
      const drawn = selector => { const node = document.querySelector(selector); return !!node && node.getBoundingClientRect().width > 1; };
      const after = getComputedStyle(title, '::after');
      const speed = document.getElementById('runtime-badge-speed');
      return {occupancy: drawn('#runtime-badge-active'), art: after.display !== 'none' && title.scrollHeight <= title.clientHeight + 0.5,
        cap: drawn('#runtime-badge-limit'), line: speed.getBoundingClientRect().height < 20,
        whole: title.scrollWidth <= title.clientWidth + 0.5, overflow: document.documentElement.scrollWidth - innerWidth,
        room: document.querySelector('#topbar .dp-page-heading').getBoundingClientRect().width,
        art18: (parseFloat(after.width) + parseFloat(after.marginLeft)) * 18 / (parseFloat(getComputedStyle(title).fontSize) || parseFloat(getComputedStyle(title, '::before').fontSize))};
    });
    const ORDER = ['occupancy', 'art', 'cap', 'line'];                   // given up first .. last
    for (const [entry, view] of [['Downloads', 'torrents'], ['Help', 'help'], ['Stats', 'stats']]) {
      await page.setViewportSize({width: 779, height: 760});
      if (entry === 'Help') {
        await page.locator('#shell-dock .dp-shell-dock-more').click();
        await page.locator('#shell-more .dp-shell-sheet-item', {hasText: 'Help'}).click();
      } else {
        await page.locator('#shell-dock .dp-shell-dock-item', {hasText: entry}).click();
      }
      await still(page);
      let previous = null;
      for (let width = 779; width >= 320; width -= 3) {
        await page.setViewportSize({width, height: 760});
        // The row's fit runs in the frame its width changes, before that frame is drawn.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        const now = await state();
        const at = `${view} at ${width}px`;
        expect(now.whole, `${at}: the title whole`).toBe(true);
        expect(now.overflow, `${at}: no sideways overflow`).toBeLessThanOrEqual(0);
        // One order: a part is shown only while every part kept longer is shown too.
        const kept = ORDER.map(part => now[part]);
        expect(kept.every((value, i) => !value || kept.slice(i + 1).every(Boolean)), `${at}: out of order ${JSON.stringify(now)}`).toBe(true);
        // Nothing given up returns as the row narrows.
        if (previous) for (const part of ORDER) expect(!now[part] || previous[part], `${at}: ${part} returned`).toBe(true);
        // The artwork goes only for want of room, never while active/max is still drawn.
        if (previous?.art && !now.art) {
          expect(now.occupancy, `${at}: the artwork went before active/max`).toBe(false);
        }
        previous = now;
      }
      expect(previous, `${view} at 320px`).toMatchObject({occupancy: false, art: false});
    }
    expect(await headerRow(page)).toEqual({inside: true, oneLine: true, height: 61});
  });

  test('the title artwork, where drawn, is beside the title at its desktop proportion with a compact gap, and goes with no room to spare', async ({page}) => {
    await open(page, {width: 779, height: 760});
    for (const [entry, width] of [['Downloads', 779], ['Stats', 779]]) {
      await page.setViewportSize({width, height: 760});
      await page.locator('#shell-dock .dp-shell-dock-item', {hasText: entry}).click();
      await still(page);
      const facts = await page.locator('#page-title').evaluate(heading => {
        const after = getComputedStyle(heading, '::after');
        const shown = heading.dataset.short ? getComputedStyle(heading, '::before') : getComputedStyle(heading);
        return {display: after.display, proportion: Math.round(parseFloat(after.width) / parseFloat(after.height) * 100) / 100,
          size: Math.round(parseFloat(after.height) / parseFloat(shown.fontSize) * 100) / 100, gap: parseFloat(after.marginLeft),
          inside: heading.scrollHeight <= heading.clientHeight + 0.5 && heading.scrollWidth <= heading.clientWidth + 0.5};
      });
      expect(facts, `${entry} at ${width}px`).toMatchObject({display: 'block', proportion: 5.53, size: 0.83, inside: true});
      expect(facts.gap).toBeLessThanOrEqual(3);
    }
    await page.screenshot({path: 'test-results/checkpoint-mobile-title-artwork-779.png', clip: {x: 0, y: 0, width: 779, height: 62}});
  });

  // Operator decision (1.0.14 Dashboard mobile recomposition 01): below 780px
  // no page shows the version -- its one element stays in #content with its
  // text, hidden by its one owner (ui-shell-brand.css) whatever the page -- and
  // the workspace reserves nothing for it: at the end of the scroll the page
  // ends its even 10px inset above the workspace's edge, which is the dock's.
  // From 780px the version stands below the active master surface again.
  test('below 780px no page shows the one version datum, its element kept, and the page ends 10px above the dock; at 780px it stands below the active master surface, inside the workspace and clear of the dock', async ({page}) => {
    await open(page, {width: 320, height: 640});
    await page.waitForFunction(() => document.getElementById('sidebar-version').textContent !== 'v…');
    // At the end of the scroll: the active page's last edge to the workspace's, and the workspace's to the dock's.
    const pageEnd = () => page.evaluate(() => {
      const content = document.getElementById('content');
      content.scrollTop = content.scrollHeight;
      const end = document.querySelector('.view.active').getBoundingClientRect().bottom;
      const workspace = content.getBoundingClientRect(), dock = document.getElementById('shell-dock').getBoundingClientRect();
      return {inset: Math.abs(workspace.bottom - end - 10) <= 0.5 ? 10 : Math.round((workspace.bottom - end) * 10) / 10, atDock: Math.abs(workspace.bottom - dock.top) <= 1.5,
        atEnd: content.scrollTop + content.clientHeight >= content.scrollHeight - 1};
    });
    const version = () => page.evaluate(() => {
      const label = document.getElementById('sidebar-version');
      const box = label.getBoundingClientRect();
      return {labels: document.querySelectorAll('.dp-app-version').length, parent: label.parentElement.id, text: label.textContent,
        display: getComputedStyle(label).display, drawn: box.width > 0 || box.height > 0};
    });
    for (const width of [320, 375, 390, 430, 600, 779, 780]) {
      await page.setViewportSize({width, height: 640});
      for (const label of width < 780 ? ['Dashboard', 'Help'] : []) {
        const button = page.locator('#shell-dock .dp-shell-dock-item', {hasText: label});
        if (await button.count()) await button.click();
        else {
          await page.locator('#shell-dock .dp-shell-dock-more').click();
          await page.locator('#shell-more .dp-shell-sheet-item', {hasText: label}).click();
        }
        await still(page);
        expect(await version(), `${width}px ${label}`).toEqual({labels: 1, parent: 'content', text: expect.stringMatching(/^v\d/),
          display: 'none', drawn: false});
        expect(await pageEnd(), `${width}px ${label}: the end of the scroll`).toEqual({inset: 10, atDock: true, atEnd: true});
      }
      if (width === 390) {
        // Every page: the one owner hides it whichever view is active.
        for (const view of ['dashboard', 'torrents', 'events', 'stats', 'settings', 'help']) {
          await page.evaluate(view => nav(document.querySelector(`#sidebar .nav-item[data-view="${view}"]:not([data-title])`)), view);
          await still(page);
          expect(await version(), `390px ${view}`).toEqual({labels: 1, parent: 'content', text: expect.stringMatching(/^v\d/),
            display: 'none', drawn: false});
        }
      }
      if (width === 780) {
        expect(await versionAtEnd(page), '780px').toEqual({labels: 1, parent: 'content', text: expect.stringMatching(/^v\d/),
          belowSurface: true, rightAligned: true, insideWorkspace: true, clearOfDock: true, atEnd: true});
      }
      await page.screenshot({path: `test-results/checkpoint-mobile-version-${width}.png`});
    }
  });

  test('crossing 779/780px: one navigation at a time, and an open sheet closes rather than outliving its shell', async ({page}) => {
    await open(page, {width: 779, height: 800});
    const shown = () => page.evaluate(() => ({dock: !!document.getElementById('shell-dock').getClientRects().length,
      sidebar: !!document.getElementById('sidebar').getClientRects().length}));
    expect(await shown()).toEqual({dock: true, sidebar: false});
    for (const opener of [() => page.locator('#shell-dock .dp-shell-dock-more').click(), () => page.locator('#theme-picker-toggle').click(),
      () => page.locator('#runtime-cap-toggle').click()]) {
      await page.setViewportSize({width: 779, height: 800});
      await opener();
      await page.setViewportSize({width: 780, height: 800});
      expect(await shown()).toEqual({dock: false, sidebar: true});
      // Read inside the first frame: the browser reports the crossing as it makes that frame, before
      // any requestAnimationFrame callback and before it is painted, so no sheet is ever drawn over
      // the new shell. A read before that frame would find a crossing nobody has been told of.
      expect(await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => resolve({
        more: document.getElementById('shell-more').matches(':popover-open'),
        theme: document.getElementById('theme-picker').matches(':popover-open'), cap: !document.getElementById('runtime-cap-menu').hidden})))))
        .toEqual({more: false, theme: false, cap: false});
    }
    // The desktop shell at 780px: rail, topbar controls and Pause All, no handheld control.
    await expect(page.locator('#sidebar')).toHaveCSS('width', '72px');
    await expect(page.locator('#topbar-actions')).toBeVisible();
    await expect(page.locator('#shell-dock')).toBeHidden();
    await page.setViewportSize({width: 779, height: 800});
    expect(await shown()).toEqual({dock: true, sidebar: false});
  });

  test('a short window and a narrowed one (the keyboard): header and dock stay put, the page keeps its room, the cap sheet stays reachable', async ({page}) => {
    await open(page, {width: 320, height: 480});
    const layout = () => page.evaluate(() => {
      const box = id => document.getElementById(id).getBoundingClientRect();
      return {header: box('topbar').top, dock: box('shell-dock').bottom, room: box('content').height, height: innerHeight};
    });
    let facts = await layout();
    expect(facts.header).toBe(0);
    expect(facts.dock).toBe(480);
    expect(facts.room).toBeGreaterThan(200);
    await page.locator('#runtime-cap-toggle').click();
    await page.locator('#runtime-cap-custom-mbps').focus();
    // The keyboard opening (interactive-widget=resizes-content) narrows the layout viewport.
    await page.setViewportSize({width: 320, height: 300});
    facts = await layout();
    expect(facts.dock).toBe(300);
    // The sheet stays inside the window and scrolls on its own: the field and
    // its action are brought into view there, never stranded below it.
    const sheet = await page.locator('#runtime-cap-menu').boundingBox();
    const bars = await page.evaluate(() => [document.getElementById('topbar').getBoundingClientRect().bottom,
      document.getElementById('shell-dock').getBoundingClientRect().top]);
    expect([sheet.y, sheet.y + sheet.height]).toEqual(bars);
    for (const id of ['#runtime-cap-custom-mbps', '#runtime-cap-menu .runtime-cap-custom .btn']) {
      await page.locator(id).scrollIntoViewIfNeeded();
      const box = await page.locator(id).boundingBox();
      expect(box.y, id).toBeGreaterThanOrEqual(bars[0] - 0.5);
      expect(box.y + box.height, id).toBeLessThanOrEqual(bars[1] + 0.5);
    }
    expect((await layout()).header).toBe(0);
    await page.keyboard.press('Escape');
    expect(await page.evaluate(() => document.querySelector('meta[name="viewport"]').content)).toContain('interactive-widget=resizes-content');
  });
});

/* ── Roles: the dock and the header as each account's authority composes them ─ */
async function signIn(browser, {username, password}, viewport = {width: 390, height: 844}) {
  const shared = username === ADMIN.username;
  const reuse = shared && adminSession.get() !== null;
  const context = await browser.newContext({baseURL: AUTH, viewport, ...(reuse ? {storageState: adminSession.get()} : {})});
  await context.addInitScript(() => document.addEventListener('downloadpulse:pulse-connected', () => { window.__dpPulseConnected = true; }));
  const page = await context.newPage();
  await noFonts(page);
  if (reuse) {
    await page.goto('/');
  } else {
    await page.goto('/login');
    await page.locator('#username').fill(username);
    await page.locator('#password').fill(password);
    await page.locator('button[type="submit"]').click();
  }
  await expect(page).not.toHaveURL(/\/login/);
  await expect(page.locator('#topbar-account-button')).toBeVisible();
  if (shared && !reuse) adminSession.remember(await context.storageState());
  return {context, page};
}

const api = (page, method, path, body) => page.evaluate(async ([method, path, body]) => {
  const response = await window.downloadPulseAuth.fetch(`/api${path}`, {
    method, headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined});
  return {status: response.status, body: await response.json().catch(() => null)};
}, [method, path, body]);

async function person(admin, name, role) {
  const account = {username: `ms-${name}-${run}`, password: `ms-${name}-${run}-pass`};
  const created = await api(admin.page, 'POST', '/accounts', {kind: 'local', role, display_name: `${name} ${run}`, ...account});
  expect(created.status).toBe(200);
  return {...account, id: created.body.id, display: `${name} ${run}`};
}

async function accountSheet(page) {
  await page.locator('#topbar-account-button').click();
  expect(await sheetOpen(page, 'topbar-account-sheet')).toBe(true);
  return page.locator('#topbar-account-sheet').evaluate(sheet => ({
    name: sheet.querySelector('.dp-topbar-account-name').textContent, role: sheet.querySelector('.dp-topbar-account-role').textContent,
    actions: [...sheet.querySelectorAll('.dp-shell-sheet-item')].map(item => item.textContent.trim())}));
}

test('roles: Admin, User and ReadOnly each get exactly their authorized dock and header, and keep My Account and Log Out', async ({browser}) => {
  expect(AUTH, 'DP_AUTH_BASE_URL must be provided by browser CI').toBeTruthy();
  const admin = await signIn(browser, ADMIN);
  expect((await dock(admin.page)).map(item => item.label)).toEqual(['Downloads', 'Stats', 'Dashboard', 'Settings', 'More']);
  await expect(admin.page.locator('#runtime-cap-toggle')).toBeVisible();
  for (const width of [320, 390]) {
    await admin.page.setViewportSize({width, height: 844});
    expect(await headerRow(admin.page), `admin ${width}px`).toEqual({inside: true, oneLine: true, height: 61});
    expect((await expectHeaderTargets(admin.page, width)).map(hit => hit.id)).toEqual(['#topbar-account-button', '#theme-toggle', '#theme-picker-toggle', '#runtime-cap-toggle']);
    expect(await admin.page.locator('#page-title').evaluate(node => node.scrollWidth <= node.clientWidth + 0.5)).toBe(true);
  }
  const own = await accountSheet(admin.page);
  expect(own.actions).toEqual(['My Account', 'Log Out']);
  expect(own.role).toBe('Admin');
  await admin.page.locator('#topbar-account-sheet .dp-shell-sheet-item', {hasText: 'My Account'}).click();
  await expect(admin.page.locator('.dp-account-dialog')).toBeVisible();
  await admin.page.keyboard.press('Escape');
  await expect(admin.page.locator('.dp-account-dialog')).toHaveCount(0);

  const user = await person(admin, 'user', 'user');
  const reader = await person(admin, 'reader', 'readonly');

  // ── User: five direct destinations, Notifications in the Settings place; no More, no cap.
  const signed = await signIn(browser, user);
  let items = await dock(signed.page);
  expect(items.map(item => [item.label, item.name])).toEqual([['Downloads', null], ['Stats', 'Statistics'], ['Dashboard', null],
    ['Notifs', 'Notifications'], ['Help', 'Help & License']]);
  expect(items[2].box.x + items[2].box.width / 2).toBeCloseTo(195, 0);
  for (const id of ['#runtime-cap-toggle', '#runtime-badge-active', '#runtime-badge-max', '#topbar-actions', '#shell-dock .dp-shell-dock-more', '#view-events']) {
    await expect(signed.page.locator(id), id).toHaveCount(0);
  }
  await expect(signed.page.locator('#runtime-badge-speed')).toBeVisible();
  await signed.page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Notifs'}).click();
  await still(signed.page);
  expect(await title(signed.page)).toBe('Notifications');
  await expect(signed.page.locator('#view-settings.active')).toHaveAttribute('data-settings-context', 'self');
  expect((await dock(signed.page)).filter(item => item.current === 'page').map(item => item.name)).toEqual(['Notifications']);
  // At 320px, with the account control: every header target whole, the title whole.
  await signed.page.setViewportSize({width: 320, height: 760});
  expect((await expectHeaderTargets(signed.page, 320)).map(hit => hit.id)).toEqual(['#topbar-account-button', '#theme-toggle', '#theme-picker-toggle']);
  expect(await signed.page.locator('#page-title').evaluate(title => title.scrollWidth <= title.clientWidth)).toBe(true);
  expect((await dock(signed.page)).find(item => item.name === 'Notifications').label).toBe('Notifs');
  expect(await headerRow(signed.page)).toEqual({inside: true, oneLine: true, height: 61});
  for (const width of [390]) {
    await signed.page.setViewportSize({width, height: 760});
    expect(await headerRow(signed.page)).toEqual({inside: true, oneLine: true, height: 61});
    await expectHeaderTargets(signed.page, width);
  }
  // The account menu rolls down from the header, never over either bar.
  await sample(signed.page, 'account');
  await signed.page.locator('#topbar-account-button').click();
  expectBounded(await frames(signed.page), 'account opening', {from: -1});
  await signed.page.keyboard.press('Escape');
  await expect(signed.page.locator('#topbar-account-button')).toBeFocused();
  await signed.page.setViewportSize({width: 320, height: 760});
  await signed.page.setViewportSize({width: 390, height: 844});
  const userSheet = await accountSheet(signed.page);
  expect(userSheet).toEqual({name: user.display, role: 'User', actions: ['My Account', 'Log Out']});
  await signed.page.keyboard.press('Escape');
  await expect(signed.page.locator('#topbar-account-button')).toBeFocused();

  // The account's own theme: chosen from the header, kept by the account, each mode apart.
  await signed.page.locator('#theme-picker-toggle').click();
  await signed.page.locator('#theme-picker [data-palette="dracula"]').click();
  await expect.poll(async () => (await api(signed.page, 'GET', '/account/appearance')).body?.dark_palette).toBe('dracula');
  await signed.page.reload();
  await expect(signed.page.locator('body')).toHaveAttribute('data-dp-palette', 'dracula');
  expect((await api(signed.page, 'GET', '/account/appearance')).body.light_palette).toBe('downloadpulse-light');

  // ── ReadOnly: four destinations, Dashboard still the middle of five, the fifth inert and empty.
  const readonly = await signIn(browser, reader);
  items = await dock(readonly.page);
  expect(items.map(item => [item.tag, item.label])).toEqual([['button', 'Downloads'], ['button', 'Stats'], ['button', 'Dashboard'],
    ['button', 'Help'], ['span', '']]);
  expect(items[2].box.x + items[2].box.width / 2).toBeCloseTo(195, 0);
  expect(await readonly.page.locator('#shell-dock .dp-shell-dock-free').evaluate(free => [free.getAttribute('aria-hidden'),
    getComputedStyle(free).pointerEvents, free.children.length, free.textContent])).toEqual(['true', 'none', 0, '']);
  for (const id of ['#runtime-cap-toggle', '#runtime-badge-active', '#view-settings', '#view-events', '#shell-more .dp-shell-sheet-item']) {
    await expect(readonly.page.locator(id), id).toHaveCount(0);
  }
  await readonly.page.setViewportSize({width: 320, height: 760});
  expect(await headerRow(readonly.page)).toEqual({inside: true, oneLine: true, height: 61});
  expect((await expectHeaderTargets(readonly.page, 320)).map(hit => hit.id)).toEqual(['#topbar-account-button', '#theme-toggle', '#theme-picker-toggle']);
  await expect(readonly.page.locator('#runtime-badge-speed')).toBeVisible();
  await readonly.page.setViewportSize({width: 390, height: 844});
  await readonly.page.locator('#shell-dock .dp-shell-dock-item', {hasText: 'Help'}).click();
  await still(readonly.page);
  expect(await title(readonly.page)).toBe('Help & License');
  expect((await accountSheet(readonly.page)).role).toBe('ReadOnly User');
  await readonly.page.screenshot({path: 'test-results/checkpoint-mobile-readonly-account.png'});
  await readonly.page.keyboard.press('Escape');

  // ── A changed authority recomposes the shell: the User demoted to ReadOnly loses Notifications.
  await expect.poll(() => signed.page.evaluate(() => window.__dpPulseConnected === true)).toBe(true);
  const reloaded = signed.page.waitForEvent('load');
  expect((await api(admin.page, 'PATCH', `/accounts/${user.id}`, {role: 'readonly'})).status).toBe(200);
  await reloaded;
  await signed.page.waitForFunction(() => document.querySelector('#shell-dock > :not(dp-signal-field)'));
  expect((await dock(signed.page)).map(item => item.label)).toEqual(['Downloads', 'Stats', 'Dashboard', 'Help', '']);

  // ── Log Out from the header's account sheet.
  await accountSheet(signed.page);
  await signed.page.locator('#topbar-account-sheet .dp-shell-sheet-item', {hasText: 'Log Out'}).click();
  await expect(signed.page).toHaveURL(/\/login/);

  for (const account of [user, reader]) await api(admin.page, 'DELETE', `/accounts/${account.id}`);
  for (const session of [admin, signed, readonly]) await session.context.close();
});
