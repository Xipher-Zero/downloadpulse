const { test, expect } = require('@playwright/test');
const { settingsAtRest } = require('./settings-at-rest');

/* DP 1.0.13 navigation and disclosure motion (ui-motion.js / ui-motion.css).
 *
 * A pager or tab slides its own surface across, the sidebar slides the main
 * view region up or down, and a Settings disclosure rolls its real height.
 * Every frame of a slide is recorded from what is drawn -- the computed
 * transforms of the outgoing copy beside the surface and of the surface's live
 * content -- so these cases prove the travel itself, not that a function was
 * called. Downloads, Activity Log and
 * Statistics data are answered by the page (mocks); the rest is the real
 * application. Motion is the browser default (no reduced motion) except in the
 * case that is about reduced motion. */

const PAGES = 10;

async function boot(page, {width = 1440, height = 900} = {}) {
  await page.setViewportSize({width, height});
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route('**/api/events/stream', () => {});              // held: no live data moves anything here
  await page.addInitScript(() => {
    window.__frames = [];
    // Which surface a scoped slide moves (ui-motion.js marks it while it runs).
    const scopeOf = el => el.id === 'content' ? 'main' : el.id === 'event-list' ? 'activity'
      : el.classList.contains('dp-downloads-table-wrap') ? 'downloads' : el.classList.contains('dp-settings-scroll') ? 'settings'
      : el.classList.contains('dp-help-scroll') ? 'help' : el.classList.contains('dp-settings-tabs') ? 'settings-nav'
      : el.classList.contains('dp-help-tabs') ? 'help-nav' : el.className;
    // What leaves (ui-motion.js): the real element the commit hid, kept in the
    // surface (data-dp-motion-outgoing), or the copy standing beside the
    // surface, whose first part moves. What arrives: the first live part
    // beside what leaves.
    const kept = surface => surface.querySelector('[data-dp-motion-outgoing]');
    const outgoing = surface => (surface.nextElementSibling?.classList.contains('dp-motion-still') ? surface.nextElementSibling : null);
    const leaving = surface => kept(surface) || outgoing(surface)?.firstElementChild;
    const live = surface => [...(kept(surface)?.parentElement || surface).children]
      .find(node => node.getClientRects().length && !node.classList.contains('dp-motion-still') && !node.hasAttribute('data-dp-motion-outgoing'));
    const style = (el, key) => (el ? getComputedStyle(el)[key] : null);
    const clips = el => !!el && getComputedStyle(el).overflowX !== 'visible' && getComputedStyle(el).overflowY !== 'visible';
    // What a surface draws now (its slide, if one is running) beside the page heading.
    const travels = a => a.effect.getKeyframes().some(k => k.transform);
    const heading = () => document.querySelector('#topbar .dp-page-heading');
    const headingMotion = () => heading()?.getAnimations().find(a => a.playState !== 'idle' && travels(a)) || null;
    const bodyMotion = surface => leaving(surface)?.getAnimations().find(travels) || null;
    const record = surface => {
      const ghost = outgoing(surface);
      const within = node => node instanceof Node && (surface.contains(node) || !!ghost?.contains(node));
      const motion = document.getAnimations().filter(a => within(a.effect?.target) && a.effect.getKeyframes().some(k => k.transform));
      return {
        t: performance.now(), scope: scopeOf(surface), axis: surface.dataset.dpMotionAxis,
        direction: surface.dataset.dpMotionDirection, step: surface.dataset.dpMotionStep,
        old: style(leaving(surface), 'transform'), new: style(live(surface), 'transform'),
        size: surface.dataset.dpMotionAxis === 'y' ? surface.getBoundingClientRect().height : surface.getBoundingClientRect().width,
        oldOpacity: Number(style(leaving(surface), 'opacity') ?? 1),
        clip: clips(surface) && (!ghost || clips(ghost)),
        durations: [...new Set(motion.map(a => a.effect.getTiming().duration))],
        panels: [...document.querySelectorAll('.view.active [data-panel]:not([hidden]):not(.dp-motion-still *), .view.active .dp-help-panel:not([hidden]):not(.dp-motion-still *)')].map(p => p.dataset.panel),
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        topbar: document.getElementById('topbar')?.getBoundingClientRect().top,
        // The page heading, the main region's companion: what it names and how it is drawn.
        heading: document.getElementById('page-title')?.textContent.trim(),
        headingMove: style(heading(), 'transform'),
        // The two clocks: the leaving content's travel and the heading's own half.
        bodyClock: bodyMotion(surface)?.currentTime ?? null,
        headingClock: headingMotion()?.currentTime ?? null,
        headingHalf: headingMotion()?.effect.getKeyframes()[0].transform === 'none' ? 'out' : 'in',
        // Where each clock was started, and how long the travel lasts.
        bodyStart: bodyMotion(surface)?.startTime ?? null,
        headingStart: headingMotion()?.startTime ?? null,
        bodyDuration: bodyMotion(surface)?.effect.getTiming().duration ?? null,
        // The distance the leaving content is set to travel (its end keyframe, px):
        // what it covers whichever frames a loaded runner draws (as ui-motion-cross-engine).
        planned: (() => {
          const end = bodyMotion(surface)?.effect.getKeyframes().at(-1)?.transform;
          if (!end || end === 'none') return null;
          const m = new DOMMatrixReadOnly(end);
          return Math.abs(surface.dataset.dpMotionAxis === 'y' ? m.m42 : m.m41);
        })(),
        sidebar: document.getElementById('sidebar')?.getBoundingClientRect().left,
      };
    };
    // Every moving surface (a Settings choice can move its panel and its
    // compact navigator's window together), at each drawn frame.
    // How each leaving travel ended: run to its end, or cut short (cancelled).
    window.__outcomes = [];
    const followed = new WeakSet();
    const tick = () => {
      for (const surface of document.querySelectorAll('.dp-motion-surface')) {
        window.__frames.push(record(surface));
        const motion = bodyMotion(surface);
        if (motion && !followed.has(motion)) {
          followed.add(motion);
          const outcome = {scope: scopeOf(surface), state: 'running'};
          window.__outcomes.push(outcome);
          motion.finished.then(() => { outcome.state = 'finished'; }, () => { outcome.state = 'cancelled'; });
        }
      }
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
    /* Each change of the page heading, read in the very task its owner makes
     * it (a mutation record, delivered before anything else runs or is drawn),
     * beside where the main region's travel stands at that instant. Drawn
     * frames show what was painted; an engine under load may draw none of a
     * travel (the compositor moves it while the main thread is busy), so the
     * ordering of the change against the travel is read here, not sampled. */
    window.__headings = [];
    document.addEventListener('DOMContentLoaded', () => {
      const title = document.getElementById('page-title');
      const content = document.getElementById('content');
      if (!title || !content) return;
      new MutationObserver(() => window.__headings.push({...record(content), sliding: content.classList.contains('dp-motion-surface')}))
        .observe(title, {childList: true, characterData: true, subtree: true});
    });
  });
}

// matrix(a, b, c, d, tx, ty) -> {x, y}; 'none' is no travel.
const shift = value => {
  const m = /matrix\(([^)]+)\)/.exec(value || '');
  if (!m) return {x: 0, y: 0};
  const n = m[1].split(',').map(Number);
  return {x: n[4], y: n[5]};
};

const clear = page => page.evaluate(() => { window.__frames = []; window.__headings = []; });
// At rest: no slide in flight and no crossfade's still copy still fading out.
const settled = page => page.waitForFunction(() => !document.querySelector('.dp-motion-surface, .dp-motion-still'));
/* The slide that just ran: its scope, direction, step, timing and how far its
 * old and new content travelled (largest displacement seen on each axis). The
 * page's content slide unless `scope` names another surface (the Settings
 * navigator's window is 'settings-nav', Help's 'help-nav'). */
async function lastSlide(page, scope = null) {
  await settled(page);
  const frames = await page.evaluate(() => window.__frames);
  scope ??= frames.filter(frame => !['settings-nav', 'help-nav'].includes(frame.scope)).at(-1)?.scope;
  if (!frames.some(frame => frame.scope === scope)) return null;
  const mine = frames.filter(frame => frame.scope === scope);
  // The last travel of this scope has ended one way or the other (its promise settles with the slide).
  const ended = await page.waitForFunction(scope => {
    const last = window.__outcomes.filter(outcome => outcome.scope === scope).at(-1);
    return last && last.state !== 'running' ? last.state : null;
  }, scope, {timeout: 5000}).then(handle => handle.jsonValue()).catch(() => 'never seen');
  const extreme = (key, axis) => mine.map(frame => shift(frame[key])[axis]).reduce((a, b) => (Math.abs(b) > Math.abs(a) ? b : a), 0);
  return {
    scope, axis: mine[0].axis, direction: mine[0].direction, step: mine[0].step,
    durations: [...new Set(mine.flatMap(frame => frame.durations))],
    old: {x: extreme('old', 'x'), y: extreme('old', 'y')}, new: {x: extreme('new', 'x'), y: extreme('new', 'y')},
    minOldOpacity: Math.min(...mine.map(frame => frame.oldOpacity)),
    // How far the leaving content is set to travel, as a share of its surface: its
    // end keyframe, not the farthest sampled frame -- the last frames of a slide may go
    // undrawn on a loaded runner (1.05 and 0.97 seen of a declared 1.40, G23/G28).
    travel: Math.max(...mine.map(frame => (frame.planned ?? 0) / frame.size)),
    // The farthest it was drawn: on that path, never beyond it.
    drawn: Math.max(...mine.map(frame => Math.abs(shift(frame.old)[mine[0].axis]) / frame.size)),
    moving: mine.filter(frame => frame.old !== 'none' || frame.new !== 'none').length,
    ended,
    panels: [...new Set(mine.flatMap(frame => frame.panels))],
    overflow: Math.max(...mine.map(frame => frame.overflow)),
    topbar: [...new Set(mine.map(frame => frame.topbar))], sidebar: [...new Set(mine.map(frame => frame.sidebar))],
    clip: [...new Set(mine.map(frame => frame.clip))],
  };
}
const noSlide = async page => {
  await page.waitForTimeout(0);
  expect(await page.evaluate(() => window.__frames.length)).toBe(0);
};

// Distance -> profile: the next position, two or three, four and more.
const PROFILE = {adjacent: {duration: 280, travel: [0.8, 1.02]}, short: {duration: 380, travel: [1.0, 1.22]},
                 long: {duration: 450, travel: [1.15, 1.42]}};
const reach = distance => (distance >= 4 ? 'long' : distance >= 2 ? 'short' : 'adjacent');

function expectSlide(slide, {scope, axis, direction, step}) {
  expect(slide, `a ${scope} slide`).not.toBeNull();
  expect({scope: slide.scope, axis: slide.axis, direction: slide.direction, step: slide.step}).toEqual({scope, axis, direction, step});
  expect(slide.durations).toEqual([PROFILE[step].duration]);
  expect(slide.moving).toBeGreaterThanOrEqual(3);                 // drawn travel over several frames
  expect(slide.clip).toEqual([true]);                              // both clipped to the surface's own box
  const sign = direction === 'forward' ? -1 : 1;                    // forward: the old leaves toward the start
  expect(Math.sign(slide.old[axis])).toBe(sign);
  expect(Math.sign(slide.new[axis])).toBe(-sign);                  // and the new arrives from the end
  const other = axis === 'x' ? 'y' : 'x';
  expect(slide.old[other]).toBe(0);
  // Distance is said by travel, capped; the fade is slight (none for the next position).
  expect(slide.travel).toBeGreaterThanOrEqual(PROFILE[step].travel[0]);
  expect(slide.travel).toBeLessThanOrEqual(PROFILE[step].travel[1]);
  expect(slide.drawn).toBeLessThanOrEqual(slide.travel + 0.005);   // what was drawn lies on that path
  expect(slide.ended, 'the leaving travel ran to its end, not cut short').toBe('finished');
  if (step === 'adjacent') expect(slide.minOldOpacity).toBe(1);
  else expect(slide.minOldOpacity).toBeGreaterThanOrEqual(0.84);
}

// ── Downloads ──────────────────────────────────────────────────────────────
async function tenPagesOfDownloads(page, {short = 0, members = () => false} = {}) {
  const requests = [];
  await page.route('**/api/torrents**', route => {
    const url = new URL(route.request().url());
    if (url.pathname !== '/api/torrents' || !url.searchParams.has('offset')) return route.fallback();
    const limit = Math.max(1, Number(url.searchParams.get('limit')) || 25);
    const offset = Math.max(0, Number(url.searchParams.get('offset')) || 0);
    requests.push({limit, offset, status: url.searchParams.get('status') || ''});
    const total = PAGES * limit - short;                             // `short`: the last page holds that many fewer
    const items = Array.from({length: Math.max(0, Math.min(limit, total - offset))}, (_, index) => {
      const id = offset + index + 1;
      return {id, name: `Transfer ${id}`, hash: `hash-${id}`, status: 'downloading', progress: 10, size_bytes: 1024,
              created_at: '2026-10-01T12:00:00Z', source: 'direct_link', label: null, current_provider_id: 'general_http',
              current_provider_name: 'HTTP & HTTPS', provider_provenance_status: 'known', extraction_status: null, source_failure_count: 0,
              queue_member: members()};
    });
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({items, total})});
  });
  return requests;
}

test('Downloads: a page turn slides only the list, across, by direction and distance; nothing else slides', async ({page}) => {
  await boot(page);
  let members = false;
  const requests = await tenPagesOfDownloads(page, {members: () => members});
  const tops = [];
  await page.route('**/api/torrents/move-to-top', route => {
    tops.push(route.request().postDataJSON());
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({outcome: 'moved', moved: 1})});
  });
  await page.goto('/');
  await page.evaluate(() => nav(document.querySelector('[data-view="torrents"]')));
  const pager = page.locator('#torrent-page-btns'), current = pager.locator('.dp-pager-current');
  await expect(current).toHaveText('1');
  const rows = page.locator('#t-tbody tr[data-torrent-id]');

  await clear(page);
  let asked = requests.length;
  await pager.locator('[aria-label="Next page"]').click();
  await expect(current).toHaveText('2');
  const next = await lastSlide(page);
  expectSlide(next, {scope: 'downloads', axis: 'x', direction: 'forward', step: 'adjacent'});
  expect(requests.length - asked).toBe(1);                            // one request, for the destination only
  await expect(rows.first()).toHaveAttribute('data-torrent-id', String(requests.at(-1).offset + 1));

  await clear(page);
  await pager.locator('[aria-label="Previous page"]').click();
  await expect(current).toHaveText('1');
  expectSlide(await lastSlide(page), {scope: 'downloads', axis: 'x', direction: 'backward', step: 'adjacent'});

  await clear(page);
  asked = requests.length;
  await pager.locator('[aria-label="Last page"]').click();
  await expect(current).toHaveText('10');
  expectSlide(await lastSlide(page), {scope: 'downloads', axis: 'x', direction: 'forward', step: 'long'});
  expect(requests.slice(asked).map(r => r.offset / r.limit + 1)).toEqual([10]);   // no page in between

  await clear(page);
  await pager.locator('[aria-label="First page"]').click();
  await expect(current).toHaveText('1');
  expectSlide(await lastSlide(page), {scope: 'downloads', axis: 'x', direction: 'backward', step: 'long'});

  // A filter, a refresh and a page change the pager did not ask for render in place.
  await clear(page);
  await page.locator('#view-torrents .ftab[data-dp-status="downloading"]').click();
  await expect.poll(() => requests.at(-1).status).toBe('downloading');
  await page.evaluate(() => loadTorrents());
  await noSlide(page);
  // That page change: Move to Top from a later page of the unfiltered Priority
  // view returns it to page 1, where the new top is shown.
  members = true;
  await page.locator('#view-torrents .ftab[data-dp-status=""]').click();
  await expect.poll(() => requests.at(-1).status).toBe('');
  await pager.locator('[aria-label="Last page"]').click();
  await expect(current).toHaveText('10');
  await settled(page);
  await clear(page);
  await rows.first().locator('.t-chk').check();
  await page.locator('#bulk-bar .dp-downloads-bulk-action--top').click();
  await expect.poll(() => tops.length).toBe(1);
  await expect(current).toHaveText('1');
  await expect(rows.first()).toHaveAttribute('data-torrent-id', '1');
  await noSlide(page);
});

// ── Activity Log ───────────────────────────────────────────────────────────
function journal(limit) {
  const total = (PAGES - 1) * limit + 7, snapshot = total;
  const ids = Array.from({length: total}, (_, index) => total - index);
  const event = id => ({id, severity: 'info', category: 'transfer', type: 'transfer.synthetic', message: `Event ${id}`,
                        transfer_id: id, occurred_at: '2026-10-09T12:00:00Z'});
  return {answer(q) {
    let start = 0, page;
    if (q.last) { page = PAGES; start = (PAGES - 1) * limit; }
    else if (q.after) { const above = ids.filter(id => id > Number(q.after)); start = Math.max(0, above.length - limit); }
    else if (q.before) start = ids.findIndex(id => id < Number(q.before));
    const items = ids.slice(start, start + limit).map(event);
    const older = ids.length - (start + items.length);
    return {items, limit, snapshot, has_more: older > 0, next_before: older > 0 ? items.at(-1).id : null,
            more_after_next: older > limit, newer_available: false, ...(q.after || q.last ? {has_newer: start > 0} : {}),
            ...(q.last ? {page} : {}), search: {text: 'none', pending: 0, complete: true}, window_start: null};
  }};
}

test('Activity Log: a page turn slides the list across; Refresh and live updates never do', async ({page}) => {
  await boot(page);
  // Auto Refresh switched off earlier in this tab session: the case turns it on itself.
  await page.addInitScript(() => sessionStorage.setItem('dp-activity-auto-refresh', 'off'));
  const requests = [];
  await page.route('**/api/events?**', route => {
    const q = Object.fromEntries(new URL(route.request().url()).searchParams);
    requests.push(q);
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(journal(Number(q.limit)).answer(q))});
  });
  await page.goto('/');
  await page.evaluate(() => { settingsData.activity_log_page_size = 50; });
  await page.evaluate(() => nav(document.querySelector('[data-view="events"]')));
  const pager = page.locator('#dp-activity-page-btns'), current = pager.locator('.dp-pager-current');
  await expect(current).toHaveText('1');

  await clear(page);
  await pager.locator('[aria-label="Next page"]').click();
  await expect(current).toHaveText('2');
  expectSlide(await lastSlide(page), {scope: 'activity', axis: 'x', direction: 'forward', step: 'adjacent'});
  expect(requests.at(-1)).toMatchObject({snapshot: '457', before: '408'});    // the snapshot's own cursor

  await clear(page);
  await pager.locator('[aria-label="Last page"]').click();
  await expect(current).toHaveText('10');
  expectSlide(await lastSlide(page), {scope: 'activity', axis: 'x', direction: 'forward', step: 'long'});

  await clear(page);
  await pager.locator('[aria-label="Previous page"]').click();
  await expect(current).toHaveText('9');
  expectSlide(await lastSlide(page), {scope: 'activity', axis: 'x', direction: 'backward', step: 'adjacent'});

  await clear(page);
  await pager.locator('[aria-label="First page"]').click();
  await expect(current).toHaveText('1');
  expectSlide(await lastSlide(page), {scope: 'activity', axis: 'x', direction: 'backward', step: 'long'});

  // Refresh and an Auto Refresh re-read are new investigations, shown in place.
  await clear(page);
  const before = requests.length;
  await page.locator('.dp-activity-refresh').click();
  await expect.poll(() => requests.length).toBe(before + 1);
  await page.evaluate(() => document.documentElement.dataset.dpPulse = 'connected');
  await page.locator('.dp-activity-live').click();
  await expect.poll(() => requests.length).toBe(before + 2);
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:activity-journal-changed', {detail: {latest: 999}})));
  await expect.poll(() => requests.length).toBe(before + 3);
  await expect(current).toHaveText('1');
  await noSlide(page);
});

// ── Settings and Help tabs ─────────────────────────────────────────────────
// The live tab: while a navigator's window slides, its outgoing copy (inert,
// hidden from assistive technology) stands beside it with the same classes.
const settingsTab = (page, id) => page.locator(`#view-settings.active .dp-settings-tabs [data-tab="${id}"]:not(.dp-motion-still *)`);

test('Settings tabs: click and keyboard slide only the panel, by tab order, never through a skipped tab', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await page.evaluate(() => nav(document.querySelector('[data-view="settings"]')));
  await expect(settingsTab(page, 'sources')).toHaveAttribute('aria-selected', 'true');

  await clear(page);
  await settingsTab(page, 'downloads').click();
  await expect(page.locator('.view.active [data-panel="downloads"]')).toBeVisible();
  let slide = await lastSlide(page);
  expectSlide(slide, {scope: 'settings', axis: 'x', direction: 'forward', step: 'adjacent'});
  expect(slide.panels.every(panel => ['sources', 'downloads'].includes(panel))).toBe(true);
  expect(slide.topbar.length).toBe(1);

  await clear(page);
  await settingsTab(page, 'maintenance').click();
  await expect(page.locator('.view.active [data-panel="maintenance"]')).toBeVisible();
  slide = await lastSlide(page);
  expectSlide(slide, {scope: 'settings', axis: 'x', direction: 'forward', step: 'long'});
  expect(slide.panels.every(panel => ['downloads', 'maintenance'].includes(panel))).toBe(true);   // no tab in between

  // Keyboard: Home is a jump back, ArrowRight one step on; focus and ARIA follow the strip at once.
  await clear(page);
  await settingsTab(page, 'maintenance').focus();
  await page.keyboard.press('Home');
  await expect(settingsTab(page, 'sources')).toBeFocused();
  await expect(settingsTab(page, 'sources')).toHaveAttribute('aria-selected', 'true');
  expectSlide(await lastSlide(page), {scope: 'settings', axis: 'x', direction: 'backward', step: 'long'});
  await clear(page);
  await page.keyboard.press('ArrowRight');
  await expect(settingsTab(page, 'downloads')).toBeFocused();
  expectSlide(await lastSlide(page), {scope: 'settings', axis: 'x', direction: 'forward', step: 'adjacent'});
  const strip = await page.locator('#view-settings.active .dp-settings-tabs [data-tab]:not(.dp-motion-still *)').evaluateAll(tabs =>
    tabs.map(tab => [tab.dataset.tab, tab.getAttribute('aria-selected'), tab.tabIndex]).filter(([, selected]) => selected === 'true'));
  expect(strip).toEqual([['downloads', 'true', 0]]);
  expect(await page.locator('.view.active [data-panel]:not([hidden])').evaluateAll(p => p.map(x => x.dataset.panel))).toEqual(['downloads']);

  // The same tab: nothing moves.
  await clear(page);
  await settingsTab(page, 'downloads').click();
  await noSlide(page);
});

test('Help tabs: the same contract; its accordions keep their state', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await page.evaluate(() => nav(document.querySelector('[data-view="help"]')));
  const tabs = page.locator('#view-help .dp-help-tab:not(.dp-motion-still *)');
  await expect(tabs.first()).toHaveAttribute('aria-selected', 'true');
  const ids = await tabs.evaluateAll(list => list.map(tab => tab.dataset.tab));
  const accordion = page.locator(`#dp-help-panel-${ids[0]} details`).first();
  const hasAccordion = await accordion.count();
  if (hasAccordion) await accordion.locator('summary').click();

  await clear(page);
  await tabs.nth(1).click();
  await expect(page.locator(`#dp-help-panel-${ids[1]}`)).toBeVisible();
  expectSlide(await lastSlide(page), {scope: 'help', axis: 'x', direction: 'forward', step: 'adjacent'});

  await clear(page);
  await tabs.nth(1).focus();
  await page.keyboard.press('End');
  await expect(tabs.last()).toBeFocused();
  const slide = await lastSlide(page);
  expectSlide(slide, {scope: 'help', axis: 'x', direction: 'forward', step: 'long'});
  expect(slide.panels.every(panel => [ids[1], ids.at(-1)].includes(panel))).toBe(true);

  await clear(page);
  await page.keyboard.press('Home');
  await expect(tabs.first()).toBeFocused();
  expectSlide(await lastSlide(page), {scope: 'help', axis: 'x', direction: 'backward', step: 'long'});
  if (hasAccordion) expect(await accordion.evaluate(node => node.open)).toBe(true);   // untouched by the slide
  expect(await tabs.evaluateAll(list => list.filter(tab => tab.tabIndex === 0).map(tab => tab.dataset.tab))).toEqual([ids[0]]);
});

// ── Sidebar ────────────────────────────────────────────────────────────────
const entry = (page, view) => page.locator(`#sidebar .nav-item[data-view="${view}"]`).first();

test('Sidebar: the main view slides up or down by the displayed order; chrome stays; no in-view slide joins it', async ({page}) => {
  await boot(page);
  await page.goto('/');
  const order = await page.locator('#sidebar .nav-item[data-view]').evaluateAll(items => items.map(item => item.dataset.view));
  expect(order).toEqual(['dashboard', 'torrents', 'events', 'stats', 'settings', 'help']);   // Admin, open mode

  await clear(page);
  await entry(page, 'torrents').click();
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  let slide = await lastSlide(page);
  expectSlide(slide, {scope: 'main', axis: 'y', direction: 'forward', step: 'adjacent'});
  expect(slide.topbar.length).toBe(1);
  expect(slide.sidebar.length).toBe(1);
  expect((await page.evaluate(() => window.__frames)).every(frame => frame.scope === 'main')).toBe(true);   // no page slide joined

  await clear(page);
  await entry(page, 'dashboard').click();
  await expect(page.locator('#view-dashboard')).toHaveClass(/\bactive\b/);
  expectSlide(await lastSlide(page), {scope: 'main', axis: 'y', direction: 'backward', step: 'adjacent'});

  await clear(page);
  await entry(page, 'help').click();                  // over Downloads, Activity Log, Statistics and Settings
  await expect(page.locator('#view-help')).toHaveClass(/\bactive\b/);
  slide = await lastSlide(page);
  expectSlide(slide, {scope: 'main', axis: 'y', direction: 'forward', step: 'long'});
  expect(await page.locator('.view.active').evaluateAll(views => views.map(view => view.id))).toEqual(['view-help']);

  // Keyboard activation slides too; the active entry, a programmatic change and a reload do not.
  await clear(page);
  await entry(page, 'stats').focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('#view-stats')).toHaveClass(/\bactive\b/);
  expectSlide(await lastSlide(page), {scope: 'main', axis: 'y', direction: 'backward', step: 'short'});
  await clear(page);
  await entry(page, 'stats').click();
  await page.evaluate(() => nav(document.querySelector('[data-view="torrents"]')));
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  await noSlide(page);
  await page.reload();                                // the address (/downloads) names the page: it opens in place
  await expect(page).toHaveURL(/\/downloads$/);
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  await noSlide(page);

  // Rapid choices: the last one wins, with one active view and entry.
  await clear(page);
  await entry(page, 'events').click();
  await entry(page, 'settings').click();
  await settled(page);
  await expect(page.locator('#view-settings.active')).toHaveCount(1);
  expect(await page.locator('#sidebar .nav-item.active').evaluateAll(items => items.map(item => item.dataset.view))).toEqual(['settings']);
  expect(await page.locator('.view.active').count()).toBe(1);
});

test('Sidebar logo: from another page it slides to the Dashboard as the Dashboard entry does; on the Dashboard nothing moves', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await entry(page, 'stats').click();
  await expect(page.locator('#view-stats')).toHaveClass(/\bactive\b/);
  await settled(page);

  await clear(page);
  await page.locator('#sidebar .logo').click();
  await expect(page.locator('#view-dashboard')).toHaveClass(/\bactive\b/);
  expectSlide(await lastSlide(page), {scope: 'main', axis: 'y', direction: 'backward', step: 'short'});
  expect(await page.locator('#sidebar .nav-item.active').evaluateAll(items => items.map(item => item.dataset.view))).toEqual(['dashboard']);

  await settled(page);
  await clear(page);
  await page.locator('#sidebar .logo').click();
  await noSlide(page);
  await expect(page.locator('#view-dashboard')).toHaveClass(/\bactive\b/);
});

test('Dashboard: the heartbeat route is read from settled cards on arrival; its clock and beats carry on', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await page.waitForFunction(() => _dashboardHeartbeat.running && _dashboardHeartbeat.route.cards.length === 6);
  const route = () => page.evaluate(() => _dashboardHeartbeat.route.cards.map(card => [card.left, card.right, card.top].map(Math.round)));
  const settledRoute = await route();
  const clock = await page.evaluate(() => ({running: _dashboardHeartbeat.running, born: _dashboardHeartbeat.beats.map(beat => beat.born)}));

  await entry(page, 'torrents').click();
  await settled(page);
  await clear(page);
  await entry(page, 'dashboard').click();
  // During the slide itself: the strip is measured from the live cards, which
  // move only as one with their view (a single vertical travel), so the route
  // -- read as differences between cards -- is the settled route.
  await page.waitForFunction(() => document.getElementById('content').classList.contains('dp-motion-surface') && document.getElementById('view-dashboard').classList.contains('active'));
  const during = await route();
  const live = await page.evaluate(() => [...document.querySelectorAll('#view-dashboard .dp-card-spark')]
    .map(svg => { const box = svg.getBoundingClientRect(); return [box.left, box.right, box.top].map(Math.round); }));
  const slide = await lastSlide(page);
  expectSlide(slide, {scope: 'main', axis: 'y', direction: 'backward', step: 'adjacent'});
  const sorted = list => [...list].sort((a, b) => a[2] - b[2] || a[0] - b[0]);
  // One rigid offset: every card's left and right as settled, every top
  // shifted by the same amount (the view's travel when it was read).
  const rigid = (list, reference) => {
    const offset = list[0][2] - reference[0][2];
    return list.map(([left, right, top]) => [left, right, top - offset]);
  };
  expect(rigid(during, settledRoute)).toEqual(settledRoute);
  expect(rigid(sorted(live), sorted(settledRoute))).toEqual(sorted(settledRoute));   // the live cards moved only with their view
  expect(await route()).toEqual(settledRoute);                       // and again once settled
  const after = await page.evaluate(() => ({running: _dashboardHeartbeat.running, born: _dashboardHeartbeat.beats.map(beat => beat.born)}));
  expect(after.running).toBe(true);
  // No restart: every beat still on the strip was born before, or after, without a reset of the ones before.
  const kept = clock.born.filter(born => after.born.includes(born));
  expect(after.born.slice(0, kept.length)).toEqual(kept);

  // A jump in, from Help.
  await entry(page, 'help').click();
  await settled(page);
  await clear(page);
  await entry(page, 'dashboard').click();
  expectSlide(await lastSlide(page), {scope: 'main', axis: 'y', direction: 'backward', step: 'long'});
  expect(await route()).toEqual(settledRoute);
});

test('Statistics: the chart takes its settled size on arrival, and a live re-read mid-slide keeps that chart', async ({page}) => {
  await boot(page);
  let version = 1;
  await page.route(url => url.pathname === '/api/stats/detail', route => {
    const period = new URL(route.request().url()).searchParams.get('period');
    const daily = [0, 1, 2].map(index => ({date: `2026-10-1${index}`, count: version + index, premium: 0, network: 0, unattributed: version + index}));
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({period, totals: {torrent_total: version},
      torrent_status: [], file_status: [], event_levels: [], transfer_methods: [], daily_completions: daily})});
  });
  await page.goto('/');
  const fit = () => page.evaluate(() => {
    const canvas = document.getElementById('daily-chart'), chart = canvas._ci, box = canvas.parentElement;
    return {chart: chart.width, height: chart.height, container: box.clientWidth, containerHeight: box.clientHeight,
            canvas: Math.round(canvas.getBoundingClientRect().width)};
  });
  for (const [from, step] of [['events', 'adjacent'], ['dashboard', 'short']]) {
    await page.evaluate(view => nav(document.querySelector(`[data-view="${view}"]`)), from);
    await clear(page);
    await page.evaluate(() => {
      window.__chart = null;
      document.addEventListener('downloadpulse:statistics-rendered', function entered(event) {
        if (event.detail?.live) return;
        window.__chart = document.getElementById('daily-chart')._ci;    // the chart this entry drew
        document.removeEventListener('downloadpulse:statistics-rendered', entered);
      });
    });
    await entry(page, 'stats').click();
    await page.waitForFunction(() => window.__chart);
    version++;
    // A live change arrives while the view is still sliding in.
    await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:statistics-invalidated')));
    expectSlide(await lastSlide(page), {scope: 'main', axis: 'y', direction: 'forward', step});
    await page.waitForFunction(() => !Chart.animator.running(document.getElementById('daily-chart')._ci));
    await expect.poll(() => page.evaluate(() => document.getElementById('daily-chart')._ci.data.datasets[0].data[0])).toBe(version);
    expect(await page.evaluate(() => document.getElementById('daily-chart')._ci === window.__chart)).toBe(true);
    const size = await fit();
    expect(Math.abs(size.chart - size.container)).toBeLessThanOrEqual(1);
    expect(Math.abs(size.canvas - size.container)).toBeLessThanOrEqual(1);
    expect(size.height).toBeGreaterThan(50);
    await page.waitForTimeout(2100);                               // past the live re-read spacing for the next round
  }
});

// ── Settings disclosures ───────────────────────────────────────────────────
/* Every frame from now until the disclosure body's own motion has started and
 * finished (at most `cap` ms): the body's drawn height and the top and height
 * of the element observed beside it. The body's own motion is played at a
 * quarter of its rate once it starts (the same keyframes and easing, only
 * longer), so "several distinct frames" measures the motion and not how many
 * frames a busy runner happens to draw in 200-250 ms. */
async function track(page, body, next, cap = 3000) {
  return page.evaluate(([bodySelector, nextSelector, limit]) => new Promise(resolve => {
    const frames = [], end = performance.now() + limit;
    let moved = false;
    // What follows is placed in its own scroll container's content, so a scroll of
    // that container (the browser keeping a returned focus in view) is neither
    // travel nor a jump of the follower: only the disclosure moves it.
    const container = node => {
      for (let el = node.parentElement; el; el = el.parentElement) {
        if (/^(auto|scroll)$/.test(getComputedStyle(el).overflowY)) return el;
      }
      return null;
    };
    const placed = node => {
      const box = container(node);
      return node.getBoundingClientRect().top - (box ? box.getBoundingClientRect().top - box.scrollTop : 0);
    };
    const sample = () => {
      const b = document.querySelector(bodySelector), n = document.querySelector(nextSelector);
      const running = !!b && b.getAnimations().length > 0;
      if (running && !moved) b.getAnimations().forEach(animation => animation.updatePlaybackRate(0.25));
      moved = moved || running;
      frames.push({height: b && !b.hidden ? b.getBoundingClientRect().height : 0, next: placed(n),
                   span: n.getBoundingClientRect().height});
      if ((moved && !running) || performance.now() > end) resolve(frames); else requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  }), [body, next, cap]);
}
// Several distinct frames strictly between the first and the last: it moved, it did not jump.
function travelled(frames, key) {
  const first = frames[0][key], last = frames.at(-1)[key];
  const between = frames.filter(frame => frame[key] > Math.min(first, last) + 1 && frame[key] < Math.max(first, last) - 1);
  return {first, last, between: new Set(between.map(frame => Math.round(frame[key]))).size};
}

async function openSettingsServices(page) {
  await page.evaluate(() => nav(document.querySelector('[data-view="settings"]')));
  await expect(page.locator('#view-settings.active [data-panel="sources"]')).toBeVisible();
}

test('Settings disclosures: every mechanism rolls its real height, and what follows moves with it', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await openSettingsServices(page);
  // 1. The canonical disclosure chip (provider, group, subsection and tuning cards).
  const bodyId = await page.locator('.view.active .dp-settings-provider-card .dp-settings-disclosure[aria-expanded="false"]').first().getAttribute('aria-controls');
  const chip = page.locator(`.view.active .dp-settings-disclosure[aria-controls="${bodyId}"]`);
  const card = `#${bodyId}`;
  const following = await page.evaluate(id => {
    const node = document.getElementById(id).closest('.dp-settings-provider-card');
    let next = node.nextElementSibling;
    while (next && !next.getClientRects().length) next = next.nextElementSibling;
    if (!next) return null;
    next.dataset.motionProbe = 'next';
    return '[data-motion-probe="next"]';
  }, bodyId);
  expect(following).not.toBeNull();
  const opening = track(page, card, following);
  await chip.click();
  let frames = await opening;
  await expect(chip).toHaveAttribute('aria-expanded', 'true');
  const grow = travelled(frames, 'next');
  expect(grow.last).toBeGreaterThan(grow.first + 20);
  expect(grow.between).toBeGreaterThanOrEqual(3);
  expect(travelled(frames, 'height').between).toBeGreaterThanOrEqual(3);
  expect(await page.locator(card).evaluate(node => node.style.height || node.style.overflow || '')).toBe('');

  // Closing with focus inside: focus returns to the chip, the body ends hidden and not inert.
  await page.locator(`${card} input, ${card} select, ${card} button`).first().focus();
  const closing = track(page, card, following);
  await chip.evaluate(node => node.click());
  await expect(chip).toBeFocused();
  frames = await closing;
  const shrink = travelled(frames, 'next');
  expect(shrink.last).toBeLessThan(shrink.first - 20);
  expect(shrink.between).toBeGreaterThanOrEqual(3);
  await expect(page.locator(card)).toBeHidden();
  expect(await page.locator(card).evaluate(node => [node.inert, node.style.height, node.getAnimations().length])).toEqual([false, '', 0]);

  // Reversal mid-motion: the last choice wins, with no animation or inline size left behind.
  await chip.click();
  await page.waitForTimeout(80);
  await chip.click();
  await expect(page.locator(card)).toBeHidden();
  await expect.poll(() => page.locator(card).evaluate(node => node.getAnimations().length)).toBe(0);
  await expect(chip).toHaveAttribute('aria-expanded', 'false');

  // 2. Additional Settings (native <details>) inside an opened provider card.
  await chip.click();
  await expect(page.locator(card)).toBeVisible();
  const details = page.locator(`${card} details.dp-settings-additional`).first();
  if (await details.count()) {
    await details.evaluate(node => {
      let next = node.nextElementSibling;
      while (next && !next.getClientRects().length) next = next.nextElementSibling;
      (next || node.parentElement.nextElementSibling).dataset.motionProbe = 'after-details';
    });
    const dBody = `${card} details.dp-settings-additional > .dp-settings-additional-body`;
    const opening2 = track(page, dBody, '[data-motion-probe="after-details"]');
    await details.locator('summary').click();
    frames = await opening2;
    expect(await details.evaluate(node => node.open)).toBe(true);
    expect(travelled(frames, 'next').between).toBeGreaterThanOrEqual(3);
    const closing2 = page.evaluate(selector => new Promise(resolve => {
      const node = document.querySelector(selector), seen = [];
      const end = performance.now() + 400;
      const sample = () => {
        seen.push({open: node.open, closing: node.dataset.dpClosing === '1',
                   chevron: getComputedStyle(node.querySelector('summary'), '::after').transform});
        if (performance.now() < end) requestAnimationFrame(sample); else resolve(seen);
      };
      requestAnimationFrame(sample);
    }), `${card} details.dp-settings-additional`);
    await details.locator('summary').click();
    const states = await closing2;
    expect(await details.evaluate(node => node.open)).toBe(false);
    // While it rolls up it is still open, but its chevron has already turned back.
    const rolling = states.filter(state => state.open && state.closing);
    expect(rolling.length).toBeGreaterThanOrEqual(3);
    expect(new Set(rolling.slice(-2).map(state => state.chevron)).has('none') || rolling.slice(-1)[0].chevron.startsWith('matrix(1, 0')).toBe(true);
  }
  await chip.click();
  await expect(page.locator(card)).toBeHidden();

  // 3. A Usenet server's Advanced panel (its own owner).
  const usenet = page.locator('.view.active .dp-settings-provider-card--usenet .dp-settings-disclosure');
  if ((await usenet.getAttribute('aria-expanded')) !== 'true') await usenet.click();
  // A new, local blank card: nothing is committed, so no server is created and
  // the Usenet collection other specs own is left alone.
  await page.locator('.view.active [data-usenet-collection] [data-usenet-action="add"]').click();
  const server = page.locator('.view.active [data-usenet-server-id=""]').last();
  const toggle = server.locator('[data-usenet-advanced-toggle]');
  const advancedId = await toggle.getAttribute('aria-controls');
  // Server cards sit side by side: the card's own height is what grows with its panel.
  await server.evaluate(node => { node.dataset.motionProbe = 'server'; });
  const opening3 = track(page, `#${advancedId}`, '[data-motion-probe="server"]');
  await toggle.click();
  frames = await opening3;
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  // The panel rolls down; the card grows with it. (Its action pair moving to
  // a row of its own is the card's existing open layout, applied at once.)
  const down = travelled(frames, 'span');
  expect(down.last).toBeGreaterThan(down.first + 20);
  expect(travelled(frames, 'height').between).toBeGreaterThanOrEqual(3);
  const closing3 = track(page, `#${advancedId}`, '[data-motion-probe="server"]');
  await toggle.click();
  frames = await closing3;
  const up = travelled(frames, 'span');
  expect(up.last).toBeLessThan(up.first - 20);
  expect(travelled(frames, 'height').between).toBeGreaterThanOrEqual(3);
  await expect(page.locator(`#${advancedId}`)).toBeHidden();
});

test('Settings disclosures: a render or reconciliation shows the final state at once, without motion', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await openSettingsServices(page);
  const chip = page.locator('.view.active .dp-settings-provider-card .dp-settings-disclosure').first();
  await chip.click();
  await expect(chip).toHaveAttribute('aria-expanded', 'true');
  await page.waitForFunction(() => !document.querySelector('.view.active .dp-settings-provider-card .card-body')?.getAnimations().length);
  await page.evaluate(() => loadSettings());
  await page.waitForFunction(() => document.querySelector('.view.active .dp-settings-tabs'));
  // Nothing in Settings is animating after a render; every body is in its final state.
  expect(await page.evaluate(() => [...document.querySelectorAll('#view-settings.active *')]
    .filter(node => node.getAnimations().some(a => a instanceof CSSAnimation === false && a.effect?.getKeyframes().some(k => 'height' in k))).length)).toBe(0);
  await noSlide(page);
});

test('Reduced motion: every navigation and disclosure lands at once, correctly', async ({page}) => {
  await page.emulateMedia({reducedMotion: 'reduce'});
  await boot(page);
  const requests = await tenPagesOfDownloads(page);
  await page.goto('/');
  await clear(page);
  await entry(page, 'torrents').click();
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  await expect(page.locator('#torrent-page-btns .dp-pager-current')).toHaveText('1');
  await page.locator('#torrent-page-btns [aria-label="Next page"]').click();
  await expect(page.locator('#torrent-page-btns .dp-pager-current')).toHaveText('2');
  expect(requests.length).toBeGreaterThan(0);
  await entry(page, 'settings').click();
  await settingsTab(page, 'maintenance').click();
  await expect(page.locator('.view.active [data-panel="maintenance"]')).toBeVisible();
  await settingsTab(page, 'sources').click();
  const bodyId = await page.locator('.view.active .dp-settings-provider-card .dp-settings-disclosure[aria-expanded="false"]').first().getAttribute('aria-controls');
  const chip = page.locator(`.view.active .dp-settings-disclosure[aria-controls="${bodyId}"]`);
  const body = page.locator(`#${bodyId}`);
  await chip.click();
  expect(await body.evaluate(node => [node.hidden, node.getAnimations().length])).toEqual([false, 0]);
  await chip.click();
  expect(await body.evaluate(node => [node.hidden, node.getAnimations().length])).toEqual([true, 0]);
  await noSlide(page);
});

test('Narrow and light: a slide stays inside its surface; nothing overflows the page', async ({page}) => {
  await boot(page, {width: 390, height: 844});
  await page.goto('/');
  await page.evaluate(() => { document.body.classList.add('light'); document.dispatchEvent(new CustomEvent('downloadpulse:theme-changed')); });
  await page.evaluate(() => nav(document.querySelector('[data-view="settings"]')));
  await expect(settingsTab(page, 'sources')).toHaveAttribute('aria-selected', 'true');
  await clear(page);
  await settingsTab(page, 'extraction').evaluate(node => node.click());
  const slide = await lastSlide(page);
  expectSlide(slide, {scope: 'settings', axis: 'x', direction: 'forward', step: 'short'});
  expect(slide.overflow).toBeLessThanOrEqual(0);
  expect(slide.clip).toEqual([true]);                              // the travelling content is clipped to its surface
});

test('Distance: the next tab, two or three, and four or more travel longer and farther; a newer choice wins mid-slide', async ({page}) => {
  await boot(page);
  await page.goto('/');
  await page.evaluate(() => nav(document.querySelector('[data-view="settings"]')));
  await expect(settingsTab(page, 'sources')).toHaveAttribute('aria-selected', 'true');
  const order = await page.locator('#view-settings.active .dp-settings-tabs [data-tab]:not(.dp-motion-still *)').evaluateAll(tabs => tabs.map(tab => tab.dataset.tab));
  const runs = [];
  let at = order[0];
  for (const target of [order[1], order[3], order[0], order.at(-1)]) {   // 1, 2, 3 and 6 positions away
    await clear(page);
    await settingsTab(page, target).click();
    await expect(page.locator(`.view.active [data-panel="${target}"]`)).toBeVisible();
    const slide = await lastSlide(page);
    const distance = Math.abs(order.indexOf(target) - order.indexOf(at));
    expectSlide(slide, {scope: 'settings', axis: 'x', direction: order.indexOf(target) > order.indexOf(at) ? 'forward' : 'backward',
                        step: reach(distance)});
    runs.push({distance, step: slide.step, duration: slide.durations[0], travel: slide.travel});
    at = target;
  }
  expect(runs.map(run => run.step)).toEqual(['adjacent', 'short', 'short', 'long']);
  const [adjacent, short, , long] = runs;
  expect(adjacent.duration).toBeLessThan(short.duration);
  expect(short.duration).toBeLessThan(long.duration);
  expect(adjacent.travel).toBeLessThan(short.travel);                // farther destinations travel farther
  expect(short.travel).toBeLessThan(long.travel);

  // A newer choice made while a slide runs wins: no queued slide, only source and newest target ever shown.
  await clear(page);
  await settingsTab(page, order[0]).click();
  await page.waitForFunction(() => document.querySelector('.dp-motion-surface'));
  await settingsTab(page, order[2]).click();
  await expect(page.locator(`.view.active [data-panel="${order[2]}"]`)).toBeVisible();
  await settled(page);
  const frames = await page.evaluate(() => window.__frames);
  expect([...new Set(frames.flatMap(frame => frame.panels))].every(panel => [order.at(-1), order[0], order[2]].includes(panel))).toBe(true);
  expect(await page.locator('.view.active [data-panel]:not([hidden])').evaluateAll(p => p.map(x => x.dataset.panel))).toEqual([order[2]]);
  await page.waitForTimeout(0);
  expect(await page.evaluate(() => document.querySelector('.dp-motion-surface'))).toBeNull();
});

// ── The dependent Skip Local Connection Confirmation cell ──────────────────
/* Settings -> Downloads -> Download Behavior & Limits -> Advanced Settings.
 * The transfer-policy write is answered by the page with the policy the
 * server would accept, so the shared backend's network policy never changes. */
async function openAdvanced(page) {
  const policy = await page.evaluate(async () => (await window.downloadPulseAuth.fetch('/api/transfer-policy')).json());
  const writes = [];
  await page.route(url => url.pathname === '/api/transfer-policy', async route => {
    if (route.request().method() !== 'PATCH') return route.fallback();
    const body = route.request().postDataJSON();
    writes.push(body);
    Object.assign(policy, body);
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({ok: true, ...policy})});
  });
  await page.evaluate(() => nav(document.querySelector('[data-view="settings"]')));
  await settingsTab(page, 'downloads').click();
  // The disclosure is pressed only once the Downloads slide has ended: a press while
  // the deck is still a motion surface opens nothing (as settings-services-batch2).
  await settingsAtRest(page);
  const chip = page.locator('.view.active .dp-settings-disclosure[aria-controls="dp-settings-section-body-download-behavior-advanced"]');
  await chip.click();
  await expect(chip).toHaveAttribute('aria-expanded', 'true');
  await page.waitForFunction(() => !document.getElementById('dp-settings-section-body-download-behavior-advanced').getAnimations().length);
  return {writes, lan: page.locator('#dp-settings-field-private-lan-connections'), skip: page.locator('#dp-settings-field-skip-private-lan-confirmation')};
}
const cell = page => page.locator('#dp-settings-field-skip-private-lan-confirmation').locator('xpath=ancestor::div[contains(@class,"dp-settings-field")][1]');
/* The cell's next opacity fade, taken in the switch's own `change` task -- after the view's
 * handler toggled `is-disabled`, before any frame can run -- and held there: its declared
 * duration, the opacity it starts from, and the control's state at that moment. Reading
 * `getAnimations()` flushes style, so a fade the change created exists and cannot have ended
 * yet; the asynchronous `transitionrun` gave no such promise (a reversal is legitimately
 * shortened to ~80 ms and, on a loaded runner, ended before its event was dispatched, so the
 * helper threw and hung). A held fade waits for the test, never for the runner's frame rate
 * (1.0.8, WS-T). No fade at the change is answered as `missing`, a failure, never a hang. */
const nextFade = page => page.evaluate(() => new Promise(resolve => {
  const lan = document.getElementById('dp-settings-field-private-lan-connections');
  const control = document.getElementById('dp-settings-field-skip-private-lan-confirmation');
  const field = control.closest('.dp-settings-field');
  const caught = event => {
    if (event.target !== lan) return;
    window.removeEventListener('change', caught);
    const fade = field.getAnimations().find(item => item.transitionProperty === 'opacity');
    if (!fade) return resolve({missing: true});
    fade.pause();
    const [first, last] = fade.effect.getKeyframes();
    resolve({duration: fade.effect.getTiming().duration, from: Number(first.opacity), to: Number(last.opacity),
             disabled: control.disabled, unavailable: field.classList.contains('is-disabled')});
  };
  // On window, bubbling: it runs after the view's own `change` handler has projected the state.
  window.addEventListener('change', caught);
}));
/* The held fade: its drawn opacity at ``ms`` into it, and then let it run on. */
const heldAt = (page, ms) => page.evaluate(at => {
  const field = document.getElementById('dp-settings-field-skip-private-lan-confirmation').closest('.dp-settings-field');
  const fade = field.getAnimations().find(item => item.transitionProperty === 'opacity');
  fade.currentTime = at;
  return Number(getComputedStyle(field).opacity);
}, ms);
const release = page => page.evaluate(() => {
  const field = document.getElementById('dp-settings-field-skip-private-lan-confirmation').closest('.dp-settings-field');
  field.getAnimations().forEach(item => item.play());
});
const lanSwitch = page => page.locator('label[for="dp-settings-field-private-lan-connections"].dp-settings-engine-tuning-toggle-control');

test('Skip Local Connection Confirmation fades with Local Network Connections, both ways, as its state changes', async ({page}) => {
  await boot(page);
  // The page's own timers are held while the On fade is held: a control that waited out the
  // fade on a timer would still be disabled (WS-T review).
  await page.clock.install();
  await page.goto('/');
  const {writes, lan, skip} = await openAdvanced(page);
  if (await lan.isChecked()) { await lanSwitch(page).click(); await expect(skip).toBeDisabled(); }
  const stored = await skip.isChecked();
  await expect.poll(() => cell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeCloseTo(0.45, 2);

  // On: a 150-220 ms fade from the unavailable appearance, and the control is available while it
  // is still fading (the fade is held part-way: the control never waits for it to end).
  let fade = nextFade(page);
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
  await lanSwitch(page).click();
  let held = await fade;
  expect(held.missing, 'the change drew no fade').toBeUndefined();
  expect(held.duration).toBeGreaterThanOrEqual(150);
  expect(held.duration).toBeLessThanOrEqual(220);
  expect(held.from).toBeCloseTo(0.45, 2);
  expect(held.to).toBeCloseTo(1, 2);
  expect(held.unavailable).toBe(false);
  await expect(lan).toBeChecked();
  // The immediate write is recorded when its request reaches this test's route, which is not
  // ordered with the change task the fade was taken in: wait for it, never read it once.
  await expect.poll(() => writes.at(-1)).toEqual({private_lan_connections: true});
  await expect(skip).toBeEnabled();
  await page.clock.resume();
  const midway = await heldAt(page, held.duration / 2);
  expect(midway).toBeGreaterThan(0.46);
  expect(midway).toBeLessThan(0.99);
  await release(page);
  await expect.poll(() => cell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeCloseTo(1, 2);
  expect(await skip.isChecked()).toBe(stored);                   // its own stored choice is untouched

  // Off: back to the same unavailable appearance, just as smoothly, unavailable from its start.
  fade = nextFade(page);
  await lanSwitch(page).click();
  held = await fade;
  expect(held.missing, 'the change drew no fade').toBeUndefined();
  expect(held.duration).toBeGreaterThanOrEqual(150);
  expect(held.duration).toBeLessThanOrEqual(220);
  expect(held.from).toBeCloseTo(1, 2);
  expect(held.to).toBeCloseTo(0.45, 2);
  expect(held.disabled).toBe(true);
  await release(page);
  await expect(lan).not.toBeChecked();
  await expect.poll(() => cell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeCloseTo(0.45, 2);
  await expect(skip).toBeDisabled();
  expect(await skip.isChecked()).toBe(stored);

  // A rapid reversal ends in the right state, turning back from where the fade was drawn (no jump).
  fade = nextFade(page);
  await lanSwitch(page).click();
  held = await fade;
  expect(held.missing, 'the change drew no fade').toBeUndefined();
  const drawn = await heldAt(page, 60);
  expect(drawn).toBeGreaterThan(0.46);
  const back = nextFade(page);
  await lanSwitch(page).click();
  const reversed = await back;
  expect(reversed.missing, 'the reversal drew no fade').toBeUndefined();
  expect(Math.abs(reversed.from - drawn)).toBeLessThan(0.02);
  expect(reversed.duration).toBeLessThan(held.duration);         // turned back, so shortened (CSS Transitions §3)
  expect(reversed.to).toBeCloseTo(0.45, 2);
  await release(page);
  await expect(lan).not.toBeChecked();
  await expect(skip).toBeDisabled();
  await expect.poll(() => cell(page).evaluate(node => Number(getComputedStyle(node).opacity))).toBeCloseTo(0.45, 2);
  // The reversal's write reaches this test's route asynchronously, like the first: wait for it.
  await expect.poll(() => writes.slice(-2)).toEqual([{private_lan_connections: true}, {private_lan_connections: false}]);
});

test('Skip Local Connection Confirmation with reduced motion: its appearance and state change at once', async ({page}) => {
  await page.emulateMedia({reducedMotion: 'reduce'});
  await boot(page);
  await page.goto('/');
  const {lan, skip} = await openAdvanced(page);
  if (await lan.isChecked()) { await lanSwitch(page).click(); await expect(skip).toBeDisabled(); }
  await lanSwitch(page).click();
  await expect(skip).toBeEnabled();
  expect(await cell(page).evaluate(node => [getComputedStyle(node).transitionDuration, getComputedStyle(node).opacity])).toEqual(['0s', '1']);
  await lanSwitch(page).click();
  await expect(skip).toBeDisabled();
  expect(await cell(page).evaluate(node => getComputedStyle(node).opacity)).toBe('0.45');
});

// ── A page turn moves at once, to a placeholder its answer crossfades into ──
/* Holds a page's answer (beyond its own delay) until the recorded turn's slide has
 * its clock set -- or, with `still`, until it has ended and that many frames
 * have been drawn after it -- so what a case says about the order of slide and
 * answer holds on a runner of any frame rate. A turn that waits for its answer
 * (or keeps sliding until it) is answered only at the cap, and the case fails. */
const afterSlide = (page, still = 0) => () => page.waitForFunction(still => {
  const frames = window.__turn?.frames || [];
  if (!still) return frames.some(frame => frame.start !== null);
  const begun = frames.findIndex(frame => frame.sliding);
  return begun >= 0 && frames.slice(begun).filter(frame => !frame.sliding).length >= still;
}, still, {timeout: 3000}).catch(() => {});
const SURFACES = {
  downloads: {surface: '#view-torrents .dp-downloads-table-wrap', placeholder: '#t-tbody[data-dp-placeholder]',
              real: '#t-tbody tr[data-torrent-id]', content: '#t-tbody', pager: '#torrent-page-btns'},
  activity: {surface: '#event-list', placeholder: '#event-list > .dp-activity-placeholder:not(.dp-motion-still)',
             real: '#event-list .dp-activity-row', content: '#event-list .dp-activity-row', pager: '#dp-activity-page-btns'},
};
/* Every frame from just before `act` until `until()` holds and the turn has
 * settled: how far the arriving image of the slide is drawn (a share of the
 * surface; 0 = in place), whether a slide runs, the placeholder's rows (and
 * the count it stands for), any text, control or tab stop inside it, the real
 * rows on screen (first label), the crossfade's still copy and content
 * opacities, whether the pager is held, when the slide's travel starts on its
 * own clock (its arriving image's animation start time plus any delay, once the
 * browser has set it) and its declared delays -- and when the page's request
 * was answered. */
async function turn(page, kind, act, until) {
  const at = SURFACES[kind];
  await page.evaluate(at => {
    const t0 = performance.now();
    window.__turn = {t0, frames: [], clickAt: null, on: true};
    document.addEventListener('pointerdown', () => { window.__turn.clickAt = performance.now() - t0; }, {capture: true, once: true});
    // Where an element is drawn along x by its transform, as a share of the surface.
    const x = (el, surface) => {
      const m = /matrix\(([^)]+)\)/.exec(el ? getComputedStyle(el).transform : '');
      return m ? Number(m[1].split(',')[4]) / surface.getBoundingClientRect().width : 0;
    };
    // The slide's own animations: the travel (transform) of the outgoing copy
    // beside the surface and of the surface's live content.
    const travels = (surface, ghost) => document.getAnimations().filter(a => a.effect?.target instanceof Node && a.effect.getKeyframes().some(k => k.transform)
      && (surface.contains(a.effect.target) || !!ghost?.contains(a.effect.target)));
    const sample = () => {
      const surface = document.querySelector(at.surface), held = document.querySelector(at.placeholder);
      const sliding = !!surface?.classList.contains('dp-motion-surface');
      const ghost = sliding && surface.nextElementSibling?.classList.contains('dp-motion-still') ? surface.nextElementSibling : null;
      const arriving = sliding ? [...surface.children].find(node => node.getClientRects().length && !node.classList.contains('dp-motion-still')) : null;
      const still = surface?.querySelector('.dp-motion-still'), real = document.querySelector(at.real), content = document.querySelector(at.content);
      const motion = sliding ? travels(surface, ghost) : [];
      window.__turn.frames.push({t: performance.now() - t0, sliding,
        x: arriving ? x(arriving, surface) : 0, oldX: ghost ? x(ghost.firstElementChild, surface) : 0,
        start: motion.filter(a => surface.contains(a.effect.target) && a.startTime !== null).map(a => a.startTime + a.effect.getTiming().delay)[0] ?? null,
        delay: motion.map(a => a.effect.getTiming().delay),
        placeholder: held ? held.querySelectorAll('.dp-page-placeholder-row').length : 0, stands: held ? held.dataset.dpPlaceholder : null,
        hidden: held ? held.getAttribute('aria-hidden') : null, text: held ? held.textContent.trim() : '',
        stops: held ? held.querySelectorAll('a, button, input, select, textarea, [tabindex]').length : 0,
        real: real ? (real.dataset.torrentId || real.querySelector('.dp-activity-message')?.textContent || '') : null,
        reals: document.querySelectorAll(at.real).length,
        still: still ? Number(getComputedStyle(still).opacity) : null,
        fade: still?.getAnimations().find(a => !a.effect.getKeyframes().some(k => k.transform))?.effect.getTiming().duration ?? null,
        opacity: content && !held ? Number(getComputedStyle(content).opacity) : null,
        pagerHeld: [...document.querySelectorAll(`${at.pager} button`)].some(button => button.disabled && !button.closest('[hidden]'))});
      if (window.__turn.on) requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  }, at);
  await act();
  await page.waitForFunction(() => !document.querySelector('.dp-motion-surface, .dp-motion-still'));
  if (until) await until();
  await page.waitForFunction(() => !document.querySelector('.dp-motion-surface, .dp-motion-still'));
  await page.evaluate(() => new Promise(requestAnimationFrame));
  return page.evaluate(path => {
    window.__turn.on = false;
    const answered = performance.getEntriesByType('resource').filter(entry => entry.name.includes(path) && entry.startTime >= window.__turn.t0)
      .map(entry => entry.responseEnd - window.__turn.t0);
    return {...window.__turn, answered};
  }, kind === 'downloads' ? '/api/torrents?' : '/api/events?');
}
/* What a recorded turn did: when it first moved, how many slides ran, whether
 * the arriving image travelled one way only, without stalling, to rest; the
 * frames that showed a placeholder; when the real page first showed. How long
 * its travel took is bracketed by drawn frames whatever their cadence: `inner`
 * from the first displaced frame to the last not yet at rest, `outer` from the
 * frame before it to the first at rest (a slow runner widens the bracket, never
 * moves it). `slideStart`: when the slide's travel starts on its own clock;
 * `delays`: the slide's declared start delays. */
function summary(record) {
  const {frames, clickAt} = record;
  // Visible travel begins when the leaving page is first drawn displaced.
  const begin = frames.findIndex(frame => frame.sliding && Math.abs(frame.oldX) > 0.002);
  const moving = begin < 0 ? [] : frames.slice(begin).filter(frame => frame.sliding);
  const starts = frames.filter((frame, index) => frame.sliding && !(frames[index - 1]?.sliding)).length;
  const xs = moving.map(frame => frame.x);
  const oneWay = xs.every((value, index) => index === 0 || Math.abs(value) <= Math.abs(xs[index - 1]) + 1e-6);
  // A stall: the arriving image drawn at the same place on two frames before it has arrived.
  const stalls = xs.filter((value, index) => index > 0 && Math.abs(value) > 0.001 && value === xs[index - 1]).length;
  const held = frames.filter(frame => frame.placeholder > 0);
  // Rendered frames between the click and the first displaced one: "at once" is
  // a few frames whatever the machine's speed, which wall-clock ms are not.
  const framesBefore = moving.length ? frames.filter(frame => frame.t > clickAt && frame.t < moving[0].t).length : null;
  const unfinished = moving.filter(frame => Math.abs(frame.x) > 0.001);
  const rest = begin < 0 ? -1 : frames.findIndex((frame, index) => index > begin && (!frame.sliding || Math.abs(frame.x) <= 0.001));
  const started = frames.find(frame => frame.start !== null);
  return {framesBefore, firstMove: moving.length ? moving[0].t - clickAt : null, slides: starts, oneWay, stalls,
          inner: unfinished.length ? unfinished.at(-1).t - unfinished[0].t : null,
          outer: begin > 0 && rest > 0 ? frames[rest].t - frames[begin - 1].t : null,
          slideStart: started ? started.start - record.t0 : null, delays: [...new Set(frames.flatMap(frame => frame.delay))],
          span: moving.length ? moving.at(-1).t - moving[0].t : 0, moving: moving.length, held,
          slideEnd: moving.length ? moving.at(-1).t : null,
          // From the first placeholder frame on, a row of the page it left is never shown again.
          after: held.length ? frames.filter(frame => frame.t >= held[0].t) : []};
}
// A placeholder is shapes only: nothing to read, nothing to reach, nothing announced.
function expectQuietPlaceholder(held) {
  expect(held.length).toBeGreaterThan(0);
  expect(held.every(frame => frame.text === '' && frame.stops === 0 && frame.hidden === 'true')).toBe(true);
}
// The crossfade: a still copy fading out over the content fading in, 140 ms, no second slide.
function expectCrossfade(record, s) {
  const fading = record.frames.filter(frame => frame.still !== null);
  expect(fading.length).toBeGreaterThanOrEqual(2);
  expect(new Set(fading.map(frame => frame.fade).filter(Boolean))).toEqual(new Set([140]));
  const stills = fading.map(frame => frame.still);
  expect(stills.every((value, index) => index === 0 || value <= stills[index - 1] + 1e-6)).toBe(true);
  expect(fading.some(frame => frame.opacity !== null && frame.opacity < 0.98), JSON.stringify(fading)).toBe(true);       // the page fades in under it
  expect(s.slides).toBe(1);
}

async function slowDownloads(page, options) {
  const requests = await tenPagesOfDownloads(page, options);
  const control = {delay: 0, fail: false, gate: null};
  await page.route('**/api/torrents**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname !== '/api/torrents' || !url.searchParams.has('offset')) return route.fallback();
    const wait = typeof control.delay === 'function' ? control.delay(url) : control.delay;
    if (wait) await new Promise(resolve => setTimeout(resolve, wait));
    if (control.gate) await control.gate();
    if (control.fail) return route.fulfill({status: 503, contentType: 'application/json', body: '{"detail":"busy"}'});
    return route.fallback();
  });
  await page.goto('/');
  await page.evaluate(() => nav(document.querySelector('[data-view="torrents"]')));
  await expect(page.locator('#torrent-page-btns .dp-pager-current')).toHaveText('1');
  await settled(page);
  return {requests, control, pager: page.locator('#torrent-page-btns'), current: page.locator('#torrent-page-btns .dp-pager-current')};
}

test('Downloads, 350 ms answer: the turn moves at once and slides without a pause to a blurred page shaped like the destination, then the page crossfades in', async ({page}) => {
  await boot(page);
  const {requests, control, pager, current} = await slowDownloads(page);
  control.delay = 350;
  control.gate = afterSlide(page);
  await clear(page);
  const asked = requests.length;
  const limit = requests.at(-1).limit;
  const record = await turn(page, 'downloads', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('2'));
  control.gate = null;
  const s = summary(record);
  // Visibly moving within a few frames of the click (the slide's own capture and
  // ease-in), long before its page is answered: the answer's latency plays no part.
  expect(s.framesBefore).toBeLessThanOrEqual(8);                    // moving within a few frames of the click
  expect(s.delays).toEqual([0]);                                     // its travel is not held back
  expect(record.answered[0] - record.clickAt).toBeGreaterThan(340);
  expect(s.slideStart).toBeGreaterThan(record.clickAt);
  expect(s.slideStart).toBeLessThan(record.answered[0]);             // its travel began, on its own clock, before the answer
  expect(s.slides).toBe(1);                                          // one slide, never paused or restarted
  expect(s.oneWay).toBe(true);
  expect(s.stalls).toBe(0);
  expect(s.inner).toBeLessThanOrEqual(280 + 50);                     // its own 280 ms, not waiting for the answer
  expect(s.outer).toBeGreaterThan(0.6 * 280);                        // ...and not cut short
  expectSlide(await lastSlide(page), {scope: 'downloads', axis: 'x', direction: 'forward', step: 'adjacent'});
  // While its page is pending: the placeholder, standing for that page's row count, and no page-1 row.
  expectQuietPlaceholder(s.held);
  expect(s.held.every(frame => frame.stands === String(limit) && frame.reals === 0 && frame.pagerHeld)).toBe(true);
  const visible = await page.evaluate(() => { const w = document.querySelector('#view-torrents .dp-downloads-table-wrap'); return w.clientHeight; });
  expect(s.held[0].placeholder).toBeLessThanOrEqual(limit);
  expect(s.held[0].placeholder * 40).toBeGreaterThanOrEqual(Math.min(limit * 40, visible - 60));   // it fills what the table shows
  // The authoritative page crossfades in, during the slide or after it, never with a second one.
  expectCrossfade(record, s);
  expect(s.after.filter(frame => frame.reals > 0).every(frame => frame.real === String(limit + 1))).toBe(true);
  expect(requests.length - asked).toBe(1);                           // only the destination is asked for
  await expect(page.locator('#t-tbody [data-dp-placeholder], #t-tbody .dp-page-placeholder-row, .dp-motion-still')).toHaveCount(0);

  // A slower answer: once the slide has ended the placeholder waits still, then resolves.
  control.delay = 900;
  control.gate = afterSlide(page, 2);
  await clear(page);
  const slow = await turn(page, 'downloads', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('3'));
  control.gate = null;
  const w = summary(slow);
  // Every frame drawn from the slide's end until the answer shows the placeholder (two at least), still.
  const waiting = w.held.filter(frame => frame.t > w.slideEnd);
  const untilAnswer = slow.frames.filter(frame => frame.t > w.slideEnd && frame.t < slow.answered[0]);
  expect(untilAnswer.length).toBeGreaterThanOrEqual(2);
  expect(untilAnswer.every(frame => frame.placeholder > 0)).toBe(true);
  expect(waiting.every(frame => !frame.sliding && frame.x === 0 && frame.placeholder === waiting[0].placeholder)).toBe(true);
  expectCrossfade(slow, w);
  expect(w.after.filter(frame => frame.reals > 0).every(frame => frame.real === String(2 * limit + 1))).toBe(true);
});

test('Downloads, fast answer: no placeholder dwell -- the real page shows as soon as it is answered, during the slide', async ({page}) => {
  await boot(page);
  const {pager, current} = await slowDownloads(page);
  const record = await turn(page, 'downloads', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('2'));
  const s = summary(record);
  expect(s.slides).toBe(1);
  expect(s.framesBefore).toBeLessThanOrEqual(8);                    // moving within a few frames of the click
  const shown = record.frames.find(frame => frame.t > record.clickAt && frame.reals > 0 && frame.real !== '1');
  expect(record.frames.filter(frame => frame.t >= record.answered[0] && frame.t < shown.t).length)
    .toBeLessThanOrEqual(6);                                         // within a few frames of its answer
  expect(shown.t).toBeLessThan(s.slideEnd);                          // ...while the slide still runs
  expect(s.held.length).toBeLessThanOrEqual(3);                      // never held up behind a placeholder
});

test('Downloads: a partial last page stands for its known row count; a failed turn crossfades back to the page it left', async ({page}) => {
  await boot(page);
  const {requests, control, pager, current} = await slowDownloads(page, {short: 4});
  const limit = requests.at(-1).limit;
  control.delay = 350;
  const last = await turn(page, 'downloads', () => pager.locator('[aria-label="Last page"]').click(), () => expect(current).toHaveText('10'));
  const s = summary(last);
  expectSlide(await lastSlide(page), {scope: 'downloads', axis: 'x', direction: 'forward', step: 'long'});
  expect(s.held.every(frame => frame.stands === String(limit - 4) && frame.placeholder === limit - 4)).toBe(true);
  await expect(page.locator('#t-tbody tr[data-torrent-id]')).toHaveCount(limit - 4);

  // Failure: the placeholder for page 9 crossfades back into page 10, which stays the page.
  control.fail = true;
  await clear(page);
  const failed = await turn(page, 'downloads', () => pager.locator('[aria-label="Previous page"]').click(),
                            () => expect(page.locator('#toasts .toast')).toHaveCount(1));
  const f = summary(failed);
  expectQuietPlaceholder(f.held);
  expectCrossfade(failed, f);
  await expect(current).toHaveText('10');
  await expect(page.locator('#t-tbody tr[data-torrent-id]').first()).toHaveAttribute('data-torrent-id', String(9 * limit + 1));
  await expect(page.locator('#t-tbody [data-dp-placeholder], .dp-page-placeholder-row')).toHaveCount(0);
  control.fail = false;
  control.delay = 0;
  const asked = requests.length;
  await pager.locator('[aria-label="Previous page"]').click();
  await expect(current).toHaveText('9');
  expect(requests.slice(asked).map(r => r.offset / r.limit + 1)).toEqual([9]);
});

test('Downloads: rapid clicks build no queue; a live refresh never restarts the turn; a newer filter wins over a pending turn', async ({page}) => {
  await boot(page);
  const {requests, control, pager, current} = await slowDownloads(page);
  control.delay = 350;
  const asked = requests.length;
  const limit = requests.at(-1).limit;
  const record = await turn(page, 'downloads', async () => {
    await pager.locator('[aria-label="Next page"]').click();
    // Clicks while pending: the pager is held, so nothing more is asked for or queued.
    await page.evaluate(() => document.querySelectorAll('#torrent-page-btns button').forEach(button => button.click()));
    await page.waitForTimeout(60);
    await page.evaluate(() => loadTorrents());                       // a live refresh of the same page meanwhile
  }, () => expect(current).toHaveText('2'));
  const s = summary(record);
  expect(s.slides).toBe(1);
  expect(s.oneWay).toBe(true);
  expect(requests.slice(asked).map(r => r.offset / r.limit + 1)).toEqual([2, 2]);   // the turn's page, refreshed; nothing else
  expect(s.after.filter(frame => frame.reals > 0).every(frame => frame.real === String(limit + 1))).toBe(true);

  // A filter chosen while a turn is pending: its own answer is shown, the turn's (slower) page never is.
  control.delay = url => (url.searchParams.get('status') ? 50 : 500);
  await clear(page);
  await pager.locator('[aria-label="Next page"]').click();
  await page.waitForTimeout(80);
  await page.locator('#view-torrents .ftab[data-dp-status="downloading"]').click();
  await expect(current).toHaveText('1');
  await page.waitForTimeout(700);                                     // past the turn's own (cancelled) answer
  await expect(page.locator('#t-tbody tr[data-torrent-id]').first()).toHaveAttribute('data-torrent-id', '1');
  await expect(current).toHaveText('1');
  await expect(page.locator('#t-tbody [data-dp-placeholder], .dp-page-placeholder-row, .dp-motion-still')).toHaveCount(0);
});

async function slowJournal(page) {
  const requests = [];
  const control = {delay: 0, refuseLast: false, fail: false, gate: null};
  await page.route('**/api/events?**', async route => {
    const q = Object.fromEntries(new URL(route.request().url()).searchParams);
    requests.push(q);
    if (q.limit !== '1' && control.delay) await new Promise(resolve => setTimeout(resolve, control.delay));
    if (q.limit !== '1' && control.gate) await control.gate();
    if (q.last && control.refuseLast) return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {
      code: 'last_page_unavailable', message: 'The last page cannot be found yet.'}})});
    if (control.fail) return route.fulfill({status: 503, contentType: 'application/json', body: '{"detail":"busy"}'});
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(journal(Number(q.limit)).answer(q))});
  });
  await page.goto('/');
  await page.evaluate(() => { settingsData.activity_log_page_size = 50; });
  await page.evaluate(() => nav(document.querySelector('[data-view="events"]')));
  await expect(page.locator('#dp-activity-page-btns .dp-pager-current')).toHaveText('1');
  await settled(page);
  return {requests, control, pager: page.locator('#dp-activity-page-btns'), current: page.locator('#dp-activity-page-btns .dp-pager-current')};
}

test('Activity Log, 350 ms answer: the same continuous turn within the frozen snapshot; a full page is known, the last one is not', async ({page}) => {
  await boot(page);
  const {requests, control, pager, current} = await slowJournal(page);
  control.delay = 350;
  control.gate = afterSlide(page);
  await clear(page);
  const record = await turn(page, 'activity', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('2'));
  control.gate = null;
  const s = summary(record);
  expect(s.framesBefore).toBeLessThanOrEqual(8);                    // moving within a few frames of the click
  expect(s.delays).toEqual([0]);                                     // its travel is not held back
  expect(record.answered.at(-1) - record.clickAt).toBeGreaterThan(340);
  expect(s.slideStart).toBeGreaterThan(record.clickAt);
  expect(s.slideStart).toBeLessThan(record.answered.at(-1));         // its travel began, on its own clock, before the answer
  expect([s.slides, s.oneWay, s.stalls], JSON.stringify(record.frames.filter(f => f.sliding))).toEqual([1, true, 0]);
  expect(s.inner).toBeLessThanOrEqual(280 + 50);
  expect(s.outer).toBeGreaterThan(0.6 * 280);
  expectSlide(await lastSlide(page), {scope: 'activity', axis: 'x', direction: 'forward', step: 'adjacent'});
  expectQuietPlaceholder(s.held);
  expect(s.held.every(frame => frame.stands === '50' && frame.reals === 0 && frame.pagerHeld)).toBe(true);   // page 2 of many: a full page
  expect(s.held.filter(frame => frame.t > s.slideEnd).every(frame => !frame.sliding)).toBe(true);
  expectCrossfade(record, s);
  expect(s.after.filter(frame => frame.reals > 0).every(frame => frame.real === 'Event 407')).toBe(true);
  expect(requests.at(-1)).toMatchObject({snapshot: '457', before: '408'});      // the snapshot's own cursor, as ever

  // Page 9 -> 10, the final page: its row count is not known, so the placeholder claims none.
  await page.evaluate(() => { const list = document.getElementById('event-list'); list.scrollTop = 0; });
  control.delay = 0;
  for (let n = 3; n <= 9; n += 1) { await pager.locator('[aria-label="Next page"]').click(); await expect(current).toHaveText(String(n)); }
  await settled(page);
  control.delay = 350;
  const final = await turn(page, 'activity', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('10'));
  const f = summary(final);
  expect(f.held.length).toBeGreaterThan(0);
  expect(f.held.every(frame => frame.stands === '')).toBe(true);
  await expect(page.locator('#event-list .dp-activity-row')).toHaveCount(7);
});

test('Activity Log: a refused Last and a failed turn come back coherently; Auto Refresh hints never restart a turn', async ({page}) => {
  await boot(page);
  // Auto Refresh switched off earlier in this tab session: the case turns it on itself.
  await page.addInitScript(() => sessionStorage.setItem('dp-activity-auto-refresh', 'off'));
  const {requests, control, pager, current} = await slowJournal(page);
  control.delay = 350;
  await pager.locator('[aria-label="Next page"]').click();
  await expect(current).toHaveText('2');
  await settled(page);
  await page.waitForFunction(() => !document.querySelector('.dp-motion-still'));

  // Last refused (409): the placeholder crossfades back into page 2, which stays; the pager says why.
  control.refuseLast = true;
  const refused = await turn(page, 'activity', () => pager.locator('[aria-label="Last page"]').click(),
                             () => expect(page.locator('#toasts .toast')).toHaveCount(1));
  const r = summary(refused);
  expectQuietPlaceholder(r.held);
  expectCrossfade(refused, r);
  await expect(current).toHaveText('2');
  await expect(page.locator('#event-list .dp-activity-row').first().locator('.dp-activity-message')).toHaveText('Event 407');
  await expect(page.locator('#event-list > .dp-activity-placeholder, .dp-motion-still')).toHaveCount(0);

  // A journal hint while a turn is pending (Auto Refresh on) neither restarts it nor replaces its page.
  control.refuseLast = false;
  control.delay = 0;
  await pager.locator('[aria-label="Previous page"]').click();
  await expect(current).toHaveText('1');
  await settled(page);
  control.delay = 350;
  await page.evaluate(() => document.documentElement.dataset.dpPulse = 'connected');
  await page.locator('.dp-activity-live').click();                    // on, following the newest page
  await settled(page);
  await page.waitForFunction(() => !document.querySelector('.dp-motion-still'));
  const asked = requests.length;
  const hinted = await turn(page, 'activity', async () => {
    await pager.locator('[aria-label="Next page"]').click();
    await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:activity-journal-changed', {detail: {latest: 999}})));
  }, () => expect(current).toHaveText('2'));
  expect(summary(hinted).slides).toBe(1);
  expect(requests.slice(asked).filter(q => q.limit !== '1').map(q => q.before ?? null)).toEqual(['408']);   // only the turn's page
  await expect(page.locator('#event-list .dp-activity-row').first().locator('.dp-activity-message')).toHaveText('Event 407');

  // A failed turn keeps the existing failure contract: its message replaces the placeholder, nothing stays blurred.
  await page.locator('.dp-activity-live').click();                    // off
  control.fail = true;
  await pager.locator('[aria-label="Next page"]').click();
  await expect(page.locator('#event-list')).toContainText('Events could not be loaded');
  await expect(page.locator('#event-list > .dp-activity-placeholder, .dp-motion-still')).toHaveCount(0);
});

test('Pagination with reduced motion: no travel and no crossfade; the authoritative page still arrives', async ({page}) => {
  await page.emulateMedia({reducedMotion: 'reduce'});
  await boot(page);
  const {requests, control, pager, current} = await slowDownloads(page);
  control.delay = 200;
  const limit = requests.at(-1).limit;
  const record = await turn(page, 'downloads', () => pager.locator('[aria-label="Next page"]').click(), () => expect(current).toHaveText('2'));
  expect(record.frames.some(frame => frame.sliding || frame.still !== null || frame.x !== 0)).toBe(false);
  await expect(page.locator('#t-tbody tr[data-torrent-id]').first()).toHaveAttribute('data-torrent-id', String(limit + 1));
  await expect(page.locator('#t-tbody [data-dp-placeholder]')).toHaveCount(0);
  const events = await slowJournal(page);
  events.control.delay = 200;
  await events.pager.locator('[aria-label="Next page"]').click();
  await expect(events.current).toHaveText('2');
  await expect(page.locator('#event-list .dp-activity-row').first().locator('.dp-activity-message')).toHaveText('Event 407');
  await expect(page.locator('.dp-motion-surface, .dp-motion-still, #event-list > .dp-activity-placeholder')).toHaveCount(0);
});


// ── The page heading moves with the main region ───────────────────────────
test('Sidebar: the page heading moves with the main region and never names a page whose content has not begun to leave', async ({page}) => {
  await boot(page);
  await page.goto('/');
  const entry = view => page.locator(`#sidebar .nav-item[data-view="${view}"]`);
  await entry('stats').click();
  await settled(page);
  for (const [from, to, direction] of [['Statistics', 'settings', 'forward'], ['Settings', 'torrents', 'backward'],
                                       ['Downloads', 'help', 'forward']]) {
    await expect(page.locator('#page-title')).toHaveText(from);
    await clear(page);
    await entry(to).click();
    await settled(page);
    const frames = (await page.evaluate(() => window.__frames)).filter(frame => frame.scope === 'main');
    const changes = await page.evaluate(() => window.__headings);
    const destination = (await page.locator('#page-title').textContent()).trim();
    expect(destination).not.toBe(from);
    const sign = direction === 'forward' ? -1 : 1;
    // Moved: what leaves has left its place (what arrives waits at its start while held).
    const bodyMoved = frame => shift(frame.old).y !== 0;
    const headingY = frame => shift(frame.headingMove).y;
    // The change itself, read in the task that made it: once, to the
    // destination, while the region slides (never before its travel, never
    // left to the slide's end), over content that has left its place -- at
    // or past the travel's midpoint, on the travel's own clock -- with the
    // heading's arriving half started where the travel started: still
    // arriving with the region, or, where the engine noticed the midpoint
    // only once the travel was over (a busy main thread while the compositor
    // drew it), at rest with it. However many frames the engine drew.
    expect(changes.map(change => change.heading)).toEqual([destination]);
    const [change] = changes;
    expect(change.sliding).toBe(true);
    expect(change.bodyClock).not.toBeNull();
    expect(Math.sign(shift(change.old).y)).toBe(sign);
    expect(change.bodyClock).toBeGreaterThanOrEqual(change.bodyDuration / 2 - 1.5);
    if (change.bodyClock < change.bodyDuration) {
      expect(change.headingHalf).toBe('in');
      expect(Math.abs(change.headingStart - change.bodyStart)).toBeLessThan(1.5);
      expect(Math.abs(change.headingClock - change.bodyClock)).toBeLessThan(1.5);
    } else {
      expect({clock: change.headingClock, move: headingY(change)}).toEqual({clock: null, move: 0});
    }
    // Until the region moves, the drawn heading names the page on screen, unmoved.
    const still = frames.filter(frame => !bodyMoved(frame));
    const firstMove = frames.findIndex(bodyMoved);
    const untilMove = firstMove < 0 ? frames.length : firstMove;
    for (const frame of frames.slice(0, untilMove)) {
      expect(frame.heading).toBe(from);
      expect(headingY(frame)).toBe(0);
    }
    // No frame names the destination over content that has not begun to leave.
    expect(still.filter(frame => frame.heading === destination && frames.indexOf(frame) < untilMove)).toEqual([]);
    // One clock: at every drawn frame of the travel the heading's own time
    // is the region's -- its leaving half up to the midpoint, naming the page
    // that leaves; its arriving half after it, naming the destination; each
    // displaced the region's way (forward: up and in from below; backward,
    // mirrored). However few frames an engine draws -- under load, none: the
    // change's own record above is read whether or not a frame was.
    const travelling = frames.filter(frame => frame.bodyClock !== null && frame.headingClock !== null && frame.bodyClock > 0);
    for (const frame of travelling) {
      const leavingHalf = frame.headingHalf === 'out';
      // Both halves run on the travel's own clock (the arriving half starts
      // where the leaving one started: ui-motion.js companion), so each reads the region's time.
      expect(Math.abs(frame.headingClock - frame.bodyClock)).toBeLessThan(1.5);
      expect(frame.heading).toBe(leavingHalf ? from : destination);
      if (headingY(frame) !== 0) expect(Math.sign(headingY(frame))).toBe(leavingHalf ? sign : -sign);
    }
    // Once one name has left, the other arrives -- never the first again. An
    // engine that draws few frames may record none of the arriving half (the
    // destination at rest is read below); any it records come after the last
    // frame that named the page it left.
    const arrived = frames.findIndex(frame => frame.heading === destination);
    if (arrived >= 0) expect(arrived).toBeGreaterThan(frames.findLastIndex(frame => frame.heading === from));
    // It is at rest, as its owner drew it, when the slide is done.
    await expect(page.locator('#topbar .dp-page-heading')).not.toHaveAttribute('data-dp-motion-companion', /.*/);
    expect(await page.locator('#topbar .dp-page-heading').evaluate(node => getComputedStyle(node).transform)).toBe('none');
  }
});

test('Sidebar with reduced motion: the page heading changes at once, with the region', async ({page}) => {
  await page.emulateMedia({reducedMotion: 'reduce'});
  await boot(page);
  await page.goto('/');
  await page.locator('#sidebar .nav-item[data-view="stats"]').click();
  await expect(page.locator('#page-title')).toHaveText('Statistics');
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  // The same task: the region and its heading are the destination's, nothing moves.
  expect(await page.evaluate(() => [document.getElementById('page-title').textContent.trim(),
    document.querySelector('.view.active').id, document.querySelectorAll('.dp-motion-surface').length])).toEqual(['Settings', 'view-settings', 0]);
});
