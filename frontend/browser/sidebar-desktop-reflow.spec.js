const { test, expect } = require('@playwright/test');

/* DP 1.0.14 universal desktop sidebar reflow.
 *
 * One width decides the desktop shell for every page: from 1560 CSS px the
 * full 240px sidebar, from 780 to 1559px the compact 72px icon rail (the same
 * sidebar, its labels faded in place). The rail keeps its section headings,
 * its icons, the brand glyph, Provider Status as indicators and the session
 * controls on one icon rail; DP's own tooltips name what is no longer written.
 * Its mid-height handle shows the same sidebar at full width above the page
 * for the moment without moving the page. Settings and Help keep their title
 * and complete tab strip on one header row through the desktop; the Dashboard
 * keeps its six cards on one row down to 1390px. */

const EXPANDED = 1560;
const COMPACT = 1559;
const RAIL = 72;
const FULL = 240;

/* The Settings or Help master header, from geometry alone (installed with
 * every page this suite opens; both have the same section navigator,
 * ui-section-nav.js). Desktop and tablet: one row. The complete strip (each
 * tab at its own width; the strip's 3px padding and 1px border) whenever the
 * copy, the 16px row gap and the strip fit the header with 4px to spare,
 * else the compact navigator, shown by its First / Last actions. Either way
 * the navigation keeps the strip's own place: centred in the header (half
 * the row gap toward the copy's side) while the copy fits in the half beside
 * it, otherwise right after the copy, the row gap apart. `borderline` marks
 * a fit within 1px of that line, where either is accepted. */
function sectionHeader(view = 'settings') {
  const rect = node => node.getBoundingClientRect();
  const root = document.getElementById(`view-${view}`);
  const headerNode = root.querySelector(`.dp-${view}-master-header`);
  const style = getComputedStyle(headerNode);
  const box = rect(headerNode);
  const inner = {left: box.left + parseFloat(style.paddingLeft), right: box.right - parseFloat(style.paddingRight)};
  const gap = parseFloat(style.columnGap);
  const parts = node => [...node.children].reduce((sum, child) => sum + rect(child).width, 0)
    + (parseFloat(getComputedStyle(node).columnGap) || 0) * (node.children.length - 1);
  const copyNode = root.querySelector(`.dp-${view}-header-copy`);
  const copy = rect(copyNode);
  const strip = root.querySelector(`.dp-${view}-tabs`);
  const s = rect(strip);
  const controlNode = root.querySelector(`.dp-${view}-nav-control`);
  const control = rect(controlNode);
  const tabNodes = [...strip.querySelectorAll('[data-tab]')];
  const tabs = tabNodes.map(rect);
  // (Tabs keep their own widths in both presentations.)
  const copyOwn = parts(copyNode);
  const margin = inner.right - inner.left - (copyOwn + gap + tabs.reduce((sum, tab) => sum + tab.width, 0) + 8 + 4);
  const compact = [...root.querySelectorAll(`.dp-${view}-nav-end`)].some(node => getComputedStyle(node).display !== 'none');
  const current = rect(strip.querySelector('[aria-selected="true"]'));
  const whole = compact
    ? current.left >= s.left - 0.5 && current.right <= s.right + 0.5
    : tabs.every(tab => tab.left >= s.left - 0.5 && tab.right <= s.right + 0.5 && Math.abs(tab.top - tabs[0].top) < 1)
      && strip.scrollWidth <= strip.clientWidth + 1;
  return {vw: innerWidth, compact, fits: margin >= 0, borderline: Math.abs(margin) < 1,
    second: control.top > copy.bottom - 4,
    inside: control.left >= copy.right + gap - 0.5 && control.right <= inner.right + 0.5 && whole,
    // Off its place: centred (plus half the gap) while the copy fits in the
    // half beside it, else right after the copy.
    offCentre: (inner.right - inner.left - control.width - gap) / 2 >= copyOwn
      ? (control.left + control.right) / 2 - (inner.left + inner.right + gap) / 2
      : control.left - (copy.left + copyOwn + gap),
    stretched: !compact && s.width > tabs.reduce((sum, tab) => sum + tab.width, 0) + 40,
    extraLine: Math.round(box.height) > Math.round(Math.max(copy.height, control.height)
      + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom) + 1)
      && Math.round(box.height) > parseFloat(style.minHeight) + 0.5};
}

// What is wrong with one Settings or Help header reading (empty when it is right).
const headerProblems = h => [
  ...(h.second ? ['second row'] : []),
  ...(h.inside ? [] : ['outside its room or clipped']),
  ...(h.extraLine ? ['extra line'] : []),
  ...(h.stretched ? ['strip stretched'] : []),
  ...(Math.abs(h.offCentre) > 1 ? ['off its centred place'] : []),
  ...(!h.borderline && h.compact === h.fits ? [h.compact ? 'compact although the strip fits' : 'complete strip although it does not fit'] : []),
];

async function open(page, width, {height = 1000} = {}) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.addInitScript(`window.__dpSectionHeader = ${sectionHeader.toString()};`);
  await page.setViewportSize({width, height});
  await page.goto('/');
  // The shell's own navigation: the sidebar from 780px, the handheld dock below.
  await expect(page.locator('#sidebar .nav-item[data-view="dashboard"]:visible, #shell-dock [data-view="dashboard"]:visible')).toBeVisible();
}

// The sidebar's width transition has finished (the real CSS transition, not a sleep).
const settledShell = page => page.waitForFunction(() =>
  document.getElementById('sidebar').getAnimations().every(animation => animation.playState !== 'running'));

async function resize(page, width, height = 1000) {
  await page.setViewportSize({width, height});
  await settledShell(page);
  // Two frames drawn at the new width: what the page paints there (Settings
  // chooses its navigation in the frame's ResizeObserver step).
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

const box = (page, selector) => page.locator(selector).first().evaluate(node => {
  const r = node.getBoundingClientRect();
  return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
});

/* What the desktop rail must keep, as a list of what is wrong with it (empty
 * when it is right): its width, the main region beside it, the three section
 * headings visible and centred on the icon rail inside the sidebar, every
 * icon on that rail, the brand glyph on it, and Provider Status shown. */
function railProblems(page) {
  return page.evaluate(({RAIL}) => {
    const problems = [];
    const rect = node => node.getBoundingClientRect();
    const sidebar = rect(document.getElementById('sidebar'));
    const main = rect(document.getElementById('main'));
    if (Math.abs(sidebar.width - RAIL) > 0.5) problems.push(`sidebar ${sidebar.width}`);
    if (Math.abs(main.left - RAIL) > 0.5 || Math.abs(main.width - (innerWidth - RAIL)) > 0.5) problems.push('main');
    const icons = [...document.querySelectorAll('#sidebar nav .nav-item .icon svg')].map(rect);
    const rail = icons[0].left + icons[0].width / 2;
    if (Math.abs(rail - RAIL / 2) > 0.5) problems.push(`rail ${rail}`);
    icons.forEach((icon, i) => { if (Math.abs(icon.left + icon.width / 2 - rail) > 0.5) problems.push(`icon ${i}`); });
    const glyph = rect(document.querySelector('#sidebar .logo-icon'));
    if (Math.abs(glyph.left + glyph.width / 2 - rail) > 0.5) problems.push('glyph');
    const headings = [...document.querySelectorAll('#sidebar nav .nav-group')];
    if (headings.map(h => h.textContent.trim().toUpperCase()).join() !== 'QUEUE,REVIEW,SYSTEM') problems.push('headings');
    headings.forEach(heading => {
      const r = rect(heading);
      const style = getComputedStyle(heading);
      if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) < 0.99 || !r.width) {
        problems.push(`heading ${heading.textContent} hidden`);
        return;
      }
      if (r.left < 0 || r.right > sidebar.right) problems.push(`heading ${heading.textContent} clipped`);
      // The letters (the start padding equals the trailing tracking) centre on the rail.
      const padding = parseFloat(style.paddingLeft);
      if (Math.abs(r.left + padding + (r.width - padding) / 2 - rail) > 1.5) problems.push(`heading ${heading.textContent} off rail`);
    });
    const footer = document.querySelector('#sidebar .sidebar-footer');
    if (footer) {
      const f = rect(footer);
      if (getComputedStyle(footer).display === 'none' || f.left < sidebar.left || f.right > sidebar.right + 0.5) problems.push('provider status');
      if (!footer.querySelectorAll('.dot').length) problems.push('provider indicators');
    }
    return problems;
  }, {RAIL});
}

test('one universal width: the full sidebar from 1560px, the compact rail below it, and back', async ({page}) => {
  await open(page, 1600);
  for (const width of [1600, EXPANDED]) {
    await resize(page, width);
    expect((await box(page, '#sidebar')).width).toBe(FULL);
    expect(await box(page, '#main')).toMatchObject({left: FULL, width: width - FULL});
    await expect(page.locator('#sidebar-handle')).toBeHidden();
    await expect(page.locator('#sidebar .nav-item[data-view="dashboard"] .nav-label')).toHaveCSS('opacity', '1');
  }
  for (const width of [COMPACT, 1440, 1000]) {
    await resize(page, width);
    expect(await railProblems(page)).toEqual([]);
    await expect(page.locator('#sidebar-handle')).toBeVisible();
    // The labels are faded in place: still each entry's accessible name.
    await expect(page.locator('#sidebar .nav-item[data-view="dashboard"] .nav-label')).toHaveCSS('opacity', '0');
    await expect(page.locator('#sidebar .nav-item[data-view="torrents"]')).toHaveAccessibleName('Downloads');
    await expect(page.locator('#sidebar .nav-item[data-view="help"]')).toHaveAccessibleName('Help & License');
  }
  // The rail gives the page back what the sidebar gave up.
  await resize(page, EXPANDED);
  const expandedMain = (await box(page, '#main')).width;
  await resize(page, COMPACT);
  expect((await box(page, '#main')).width - expandedMain).toBe(FULL - RAIL - 1);
  await resize(page, 1600);
  expect((await box(page, '#sidebar')).width).toBe(FULL);
  await expect(page.locator('#sidebar')).not.toHaveClass(/sidebar-overlay-open/);
});

test('negative control: the rail check fails when a section heading or Provider Status goes missing', async ({page}) => {
  await open(page, 1440);
  expect(await railProblems(page)).toEqual([]);
  const review = page.locator('#sidebar nav .nav-group', {hasText: 'Review'});
  await review.evaluate(heading => { heading.style.display = 'none'; });
  expect(await railProblems(page)).toEqual(['heading Review hidden']);
  await review.evaluate(heading => { heading.style.display = ''; });
  await page.addStyleTag({content: '#sidebar .sidebar-footer { display: none !important; }'});
  expect(await railProblems(page)).toEqual(['provider status']);
});

/* Every animation frame from now until `act` has finished and the sidebar's
 * change is over (its width settled and its reflow mark gone): the window
 * width, the sidebar's drawn width and mark, how far its edge passes over the
 * page and over the page's content (the page's clear inset is #content's
 * leading padding), and -- on Settings or Help -- whether the navigation is
 * on a second row. Each decides its navigation when the page's width has
 * changed (its ResizeObserver, after a frame's animation callbacks), so its
 * header is also read by an observer created after the page's own -- the
 * state that frame paints -- into window.__dpHeaders (paintedProblems). */
async function framesDuring(page, view, act) {
  await page.evaluate(view => {
    const rect = node => node.getBoundingClientRect();
    window.__dpFrames = [];
    window.__dpHeaders = [];
    window.__dpStop = false;
    window.__dpHeaderObserver?.disconnect();
    if (view) {
      window.__dpHeaderObserver = new ResizeObserver(() => window.__dpHeaders.push(window.__dpSectionHeader(view)));
      window.__dpHeaderObserver.observe(document.querySelector(`#view-${view} .dp-${view}-master-header`));
    }
    const sample = () => {
      const sidebarNode = document.getElementById('sidebar');
      const sidebar = rect(sidebarNode);
      const main = rect(document.getElementById('main'));
      const content = document.getElementById('content');
      const inset = parseFloat(getComputedStyle(content).paddingLeft);
      const frame = {vw: innerWidth, sidebar: sidebar.width, mainLeft: main.left, mainWidth: main.width,
        overlap: sidebar.right - main.left, contentCovered: sidebar.right - (rect(content).left + inset),
        shadow: getComputedStyle(sidebarNode).boxShadow,
        mark: sidebarNode.classList.contains('sidebar-reflowing') ? sidebarNode.dataset.sidebarReflow || 'unnamed' : '',
        labelOpacity: Number(getComputedStyle(sidebarNode.querySelector('.nav-label')).opacity)};
      if (view) {
        const h = window.__dpSectionHeader(view);
        Object.assign(frame, {second: h.second,
          copyCovered: sidebar.right - document.querySelector(`#view-${view} .dp-${view}-header-copy`).getBoundingClientRect().left});
      }
      window.__dpFrames.push(frame);
      if (!window.__dpStop) requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  }, view);
  await act();
  await page.waitForFunction(() => {
    const sidebar = document.getElementById('sidebar');
    return !sidebar.classList.contains('sidebar-reflowing') && sidebar.dataset.sidebarReflow === undefined
      && sidebar.getAnimations({subtree: true}).every(animation => animation.playState !== 'running' || animation.effect.getTiming().iterations === Infinity);
  });
  // Four frames drawn after the settle, each sampled: "at rest frame by frame" is shown
  // over frames that were drawn, not over however many a runner managed (as 1f439ce).
  return page.evaluate(() => new Promise(resolve => {
    let drawn = 0;
    const frame = () => {
      if (++drawn < 4) return requestAnimationFrame(frame);
      window.__dpStop = true;
      window.__dpHeaderObserver?.disconnect();
      resolve(window.__dpFrames);
    };
    requestAnimationFrame(frame);
  }));
}

// The header's tab strip is on a second row (Settings or Help), at rest.
const restRow = (page, view) => page.evaluate(view => {
  const root = document.getElementById(`view-${view}`);
  return root.querySelector(`.dp-${view}-tabs`).getBoundingClientRect().top
    > root.querySelector(`.dp-${view}-header-copy`).getBoundingClientRect().bottom - 4;
}, view);

// Every header the last framesDuring painted: what was wrong, by width.
const paintedProblems = page => page.evaluate(headerProblems => {
  const problems = eval(headerProblems);
  const headers = window.__dpHeaders;
  if (!headers.length) return ['no header was read'];
  return [...new Set(headers.flatMap(h => problems(h).map(problem => `${problem} at ${h.vw}`)))];
}, `(${headerProblems.toString()})`);

const changes = values => values.reduce((count, value, i) => count + (i && value !== values[i - 1] ? 1 : 0), 0);

// The window moving a frame's width at a time, as a dragged window edge does.
// With `hold`, the step that starts the sidebar's change holds that change 160ms on (as the
// abrupt-change case does) for two drawn frames, then lets it run on: the motion is observed
// part-way whatever the runner's frame rate -- a loaded runner can draw no frame inside a
// 200-250ms transition. Returns whether a moving sidebar was held (a change taken at once,
// or none, is not). The whole change is held, as one: the page hears of the window's change
// (its resize and media-query change, where app.js marks the persistent change and the
// stylesheet starts the yield of the page's room beside the width) in the next rendering
// update, before that frame's animation callbacks -- a style read before then already finds
// the width transition running alone. So the width is held where it is until that frame has
// reported the change, and then everything the change runs is put 160ms on together.
async function drag(page, from, to, step, {hold = false} = {}) {
  const sign = Math.sign(to - from);
  let held = false;
  for (let width = from; sign * (to - width) >= 0; width += sign * step) {
    await page.setViewportSize({width, height: 1000});
    if (hold && !held) {
      held = await page.evaluate(async () => {
        const sidebar = document.getElementById('sidebar');
        const moving = sidebar.getAnimations();
        if (!moving.some(animation => animation.transitionProperty === 'width')) return false;
        for (const animation of moving) animation.pause();
        await new Promise(requestAnimationFrame);
        const animations = sidebar.getAnimations();
        for (const animation of animations) { animation.pause(); animation.currentTime = 160; }
        await new Promise(requestAnimationFrame);
        await new Promise(requestAnimationFrame);
        for (const animation of animations) animation.play();
        return true;
      });
    }
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
  }
  return held;
}

test('a window dragged across 1560px animates the persistent change, the page keeping its room, and reduced motion makes it immediate', async ({page}) => {
  await open(page, 1600);
  const transition = await page.evaluate(() => getComputedStyle(document.getElementById('sidebar')).transitionProperty);
  expect(transition).toContain('width');
  for (const [from, to] of [[1600, 1500], [1500, 1600]]) {
    let held = false;
    const frames = await framesDuring(page, null, async () => { held = await drag(page, from, to, 8, {hold: true}); });
    // Animated: the sidebar passes through the widths between, and the change
    // is the persistent one throughout (never taken at once).
    expect(held, 'the crossing started a width transition').toBe(true);
    expect(frames.some(frame => frame.sidebar > RAIL + 1 && frame.sidebar < FULL - 1)).toBe(true);
    expect(frames.filter(frame => frame.mark === 'immediate')).toEqual([]);
    for (const frame of frames) {
      // The page never has less room than at the narrowest resting width the
      // window passes through (1560px with the full sidebar) ...
      expect(frame.mainWidth).toBeGreaterThanOrEqual(Math.min(frame.vw - (frame.vw >= EXPANDED ? FULL : RAIL), EXPANDED - FULL) - 0.5);
      // ... and the moving edge passes over the page by no more than the
      // window has lost below 1560px (how much of the page that reaches
      // depends on the drag's speed: the Gate 9 packet measures it).
      expect(frame.overlap, JSON.stringify(frame)).toBeLessThanOrEqual(Math.max(0, EXPANDED - frame.vw) + 0.5);
      expect(frame.mainLeft).toBeGreaterThanOrEqual(RAIL - 0.5);
    }
    expect(frames.at(-1).sidebar).toBe(to >= EXPANDED ? FULL : RAIL);
  }
  expect((await box(page, '#main')).left).toBe(FULL);

  // Reduced motion: every change is immediate, and nothing is marked or left behind.
  await page.emulateMedia({reducedMotion: 'reduce'});
  for (const act of [() => page.setViewportSize({width: 1440, height: 1000}), () => drag(page, 1440, 1600, 16), () => page.setViewportSize({width: 1440, height: 1000})]) {
    const frames = await framesDuring(page, null, act);
    expect(frames.filter(frame => frame.sidebar !== (frame.vw >= EXPANDED ? FULL : RAIL) || frame.mark)).toEqual([]);
    expect(await page.evaluate(() => document.getElementById('sidebar').getAnimations().length)).toBe(0);
  }
});

/* A window that changes by more than the page's clear inset at once (a snap,
 * maximise or restore) takes the new sidebar width in that same frame, either
 * way: every frame is the page's resting layout at that frame's window width
 * -- the header's row included -- and the sidebar never passes over the page. */
for (const view of ['settings', 'help']) {
  test(`abrupt window changes take the ${view} page straight to its resting layout, frame by frame`, async ({page}) => {
    await open(page, 1600);
    await page.locator(`#sidebar .nav-item[data-view="${view}"]:not([data-title])`).click();
    await expect(page.locator(`#view-${view} .dp-${view}-tabs [data-tab]`).first()).toBeVisible();
    const cases = [[1600, 1559], [1700, 1540], [1600, 1500], [1600, 1440], [1920, 1400]];
    const rest = {};
    for (const width of new Set(cases.flat())) {
      await resize(page, width);
      rest[width] = await restRow(page, view);
    }
    for (const [from, to] of [...cases, ...cases.map(([a, b]) => [b, a])]) {
      await resize(page, from);
      const frames = await framesDuring(page, view, () => page.setViewportSize({width: to, height: 1000}));
      const label = `${view} ${from}->${to}`;
      const after = frames.filter(frame => frame.vw === to);
      expect(after.length, label).toBeGreaterThan(3);
      for (const frame of frames) {
        expect(frame.sidebar, label).toBe(frame.vw >= EXPANDED ? FULL : RAIL);
        expect(frame.overlap, label).toBeLessThanOrEqual(0.5);
        expect(frame.copyCovered, label).toBeLessThanOrEqual(0);
        expect(frame.second, `${label} at ${frame.vw}`).toBe(rest[frame.vw]);
      }
      expect(await paintedProblems(page), label).toEqual([]);
      expect(after.some(frame => frame.mark === 'immediate'), label).toBe(true);
      expect(changes([rest[from], ...frames.map(frame => frame.second), rest[to]]), label).toBe(rest[from] === rest[to] ? 0 : 1);
      expect(await restRow(page, view), label).toBe(rest[to]);
    }
    expect((await box(page, '#main')).left).toBe(FULL);   // 1920: the full sidebar
  });
}

/* A further abrupt change while the sidebar is still moving -- narrowing on,
 * widening back, or narrowing again during an expansion -- takes the new
 * width in that frame too, and the change's mark is gone once it is over. */
test('an abrupt change while the sidebar is moving settles at once in either direction and leaves nothing behind', async ({page}) => {
  await open(page, 1600);
  await page.locator('#sidebar .nav-item[data-view="settings"]:not([data-title])').click();
  await expect(page.locator('#view-settings .dp-settings-tabs [data-tab]').first()).toBeVisible();
  for (const [start, cross, then] of [[1568, 1552, 1400], [1568, 1552, 1600], [1552, 1568, 1920], [1552, 1568, 1440]]) {
    await resize(page, start);
    const label = `${start}->${cross}->${then}`;
    const frames = await framesDuring(page, 'settings', async () => {
      await page.setViewportSize({width: cross, height: 1000});
      // The sidebar is moving: the whole change (its width and min-width
      // transitions and the yield, which share one timing) is put 160ms on --
      // past the collapse's 60ms delay into its 200ms, or 160 of the
      // expansion's 250ms -- and drawn there for one frame. It is not waited
      // for: a loaded runner can draw no frame at all inside it. As the
      // drag's hold does: first the page has registered the crossing (marked
      // persistent) and its width is moving, seen frame by frame in the page;
      // that is paused, one rendering update lets the yield start, and only
      // then is every animation of the change frozen at 160ms. It stays frozen
      // until the second change, which so arrives while the sidebar is moving.
      await page.evaluate(() => new Promise((resolve, reject) => {
        const sidebar = document.getElementById('sidebar');
        const until = performance.now() + 2000;
        const look = () => {
          const moving = sidebar.getAnimations();
          if (sidebar.dataset.sidebarReflow === 'persistent' && moving.some(animation => animation.transitionProperty === 'width')) {
            for (const animation of moving) animation.pause();
            requestAnimationFrame(() => {
              for (const animation of sidebar.getAnimations()) { animation.pause(); animation.currentTime = 160; }
              requestAnimationFrame(() => resolve());
            });
          } else if (performance.now() > until) {
            reject(new Error(`the sidebar is not moving (reflow ${sidebar.dataset.sidebarReflow ?? 'none'})`));
          } else {
            requestAnimationFrame(look);
          }
        };
        look();
      }));
      await page.setViewportSize({width: then, height: 1000});
      // Four frames drawn at the new width, each sampled: "settled" is shown
      // over frames that were drawn, not over however many a runner managed
      // between the settle and the end of sampling.
      await page.evaluate(() => new Promise(done => {
        let drawn = 0;
        const frame = () => (++drawn === 4 ? done() : requestAnimationFrame(frame));
        requestAnimationFrame(frame);
      }));
    });
    const moving = frames.filter(frame => frame.vw === cross && frame.sidebar > RAIL + 1 && frame.sidebar < FULL - 1);
    expect(moving.length, label).toBeGreaterThan(0);
    expect(moving.every(frame => frame.mark === 'persistent'), label).toBe(true);
    const settled = frames.filter(frame => frame.vw === then);
    expect(settled.length, label).toBeGreaterThan(3);
    for (const frame of settled) expect(frame.sidebar, label).toBe(then >= EXPANDED ? FULL : RAIL);
    for (const frame of frames) {
      expect(frame.contentCovered, label).toBeLessThanOrEqual(0.5);
      expect(frame.second, label).toBe(false);
    }
    expect(await paintedProblems(page), label).toEqual([]);
    expect(await page.evaluate(() => {
      const sidebar = document.getElementById('sidebar');
      return {mark: sidebar.className.includes('sidebar-reflowing'), data: sidebar.dataset.sidebarReflow ?? null,
        margin: getComputedStyle(sidebar).marginRight, transition: getComputedStyle(sidebar).transitionProperty.includes('width')};
    }), label).toEqual({mark: false, data: null, margin: '0px', transition: true});
  }
});

/* Continuous drags at 8 and 16px a frame, both directions, Settings and
 * Help: the accepted motion. The header keeps its one row in every frame
 * and the navigation it paints is right for its width, the page never
 * has less room than at 1560px, and the moving edge passes over the page by
 * no more than the window has lost below 1560px. (How far that reaches into
 * the header depends on the drag's real speed, which a headless browser's
 * frames do not fix; the Gate 9 packet measures it.) */
for (const view of ['settings', 'help']) {
  test(`continuous drags across 1560px keep the ${view} header's row and the accepted motion`, async ({page}) => {
    await open(page, 1640);
    await page.locator(`#sidebar .nav-item[data-view="${view}"]:not([data-title])`).click();
    await expect(page.locator(`#view-${view} .dp-${view}-tabs [data-tab]`).first()).toBeVisible();
    for (const step of [8, 16]) {
      for (const [from, to] of [[1640, 1480], [1480, 1640]]) {
        await resize(page, from);
        const label = `${view} ${from}->${to} at ${step}px a frame`;
        let held = false;
        const frames = await framesDuring(page, view, async () => { held = await drag(page, from, to, step, {hold: true}); });
        expect(frames.filter(frame => frame.mark === 'immediate'), label).toEqual([]);
        expect(held, `${label}: the crossing started a width transition`).toBe(true);
        expect(frames.some(frame => frame.sidebar > RAIL + 1 && frame.sidebar < FULL - 1), label).toBe(true);
        expect(await paintedProblems(page), label).toEqual([]);
        for (const frame of frames) {
          expect(frame.second, `${label} at ${frame.vw}`).toBe(false);
          expect(frame.mainWidth, label).toBeGreaterThanOrEqual(EXPANDED - FULL - 0.5);
          expect(frame.overlap, label).toBeLessThanOrEqual(Math.max(0, EXPANDED - frame.vw) + 0.5);
        }
      }
    }
  });
}

/* The overlay is not the persistent change: an abrupt window change while it
 * is open, or the overlay opened right after one, never moves the page, and
 * the overlay keeps its own animation. */
test('the overlay keeps its motion and the page its place around abrupt window changes', async ({page}) => {
  await open(page, 1600);
  await page.setViewportSize({width: 1440, height: 1000});
  // Opened while the abrupt change's mark is still there: animated, the page unmoved.
  const opening = await framesDuring(page, null, () => page.locator('#sidebar-handle').click());
  expect(opening.some(frame => frame.sidebar > RAIL + 1 && frame.sidebar < FULL - 1)).toBe(true);
  for (const frame of opening) expect([frame.mainLeft, frame.mainWidth]).toEqual([RAIL, 1440 - RAIL]);
  const during = await framesDuring(page, null, () => page.setViewportSize({width: 1300, height: 1000}));
  for (const frame of during) {
    expect([frame.sidebar, frame.mainLeft, frame.mainWidth]).toEqual([FULL, RAIL, frame.vw - RAIL]);
    expect(['', 'overlay']).toContain(frame.mark);
  }
  await expect(page.locator('#sidebar')).toHaveClass(/sidebar-overlay-open/);
  const closing = await framesDuring(page, null, () => page.locator('#sidebar-handle').click());
  expect(closing.some(frame => frame.sidebar > RAIL + 1 && frame.sidebar < FULL - 1)).toBe(true);
  for (const frame of closing) expect([frame.mainLeft, frame.mainWidth]).toEqual([RAIL, 1300 - RAIL]);
  expect(await railProblems(page)).toEqual([]);
});

/* The rail's other edge, 779/780px, is the drawer's: a change of kind, not
 * of width. Dragged or at once, in either direction, the sidebar takes its
 * new place in the change's own frame -- the page beside the rail, or the
 * whole width beside the hidden drawer -- never an in-flow width narrowing
 * the page and giving it back, nor the drawer sliding away over it. */
test('crossing between the handheld shell and the rail changes the sidebar at once and never narrows or covers the page', async ({page}) => {
  await open(page, 760);
  for (const act of [() => drag(page, 768, 792, 4), () => drag(page, 792, 768, 4),
    () => page.setViewportSize({width: 1051, height: 1000}), () => page.setViewportSize({width: 700, height: 1000})]) {
    const frames = await framesDuring(page, null, act);
    for (const frame of frames) {
      expect(['', 'drawer']).toContain(frame.mark);
      expect(frame.overlap, JSON.stringify(frame)).toBeLessThanOrEqual(0.5);
      expect([frame.mainLeft, frame.mainWidth], JSON.stringify(frame))
        .toEqual(frame.vw >= 780 ? [RAIL, frame.vw - RAIL] : [0, frame.vw]);
      if (frame.vw >= 780) expect(frame.sidebar).toBe(RAIL);
    }
  }
  await resize(page, 1051);
  expect(await railProblems(page)).toEqual([]);
});

/* The labels: faded out on the rail and in on the full sidebar, through the
 * accepted fade when dragged and at once on an abrupt change. */
test('the labels fade with a dragged change and follow an abrupt one at once', async ({page}) => {
  await open(page, 1600);
  // The fade is the browser's own opacity transition (90ms to the rail). Its run
  // and end events say it happened at any frame rate; a frame sampled inside the
  // 90ms is not guaranteed where requestAnimationFrame slows during resizes.
  await page.evaluate(() => {
    const label = document.querySelector('#sidebar .nav-label');
    window.__dpLabelFade = [];
    for (const type of ['transitionrun', 'transitionend', 'transitioncancel']) {
      label.addEventListener(type, event => {
        if (event.target === label && event.propertyName === 'opacity') window.__dpLabelFade.push([type, event.elapsedTime]);
      });
    }
  });
  const dragged = await framesDuring(page, null, () => drag(page, 1576, 1544, 8));
  const fade = await page.evaluate(() => window.__dpLabelFade);
  expect(fade.some(([type]) => type === 'transitionrun')).toBe(true);
  expect(fade.at(-1)?.[0]).toBe('transitionend');     // it ran to its end (never cut short)
  expect(fade.at(-1)[1]).toBeGreaterThan(0);          // over time, not at once
  expect(dragged.at(-1).labelOpacity).toBe(0);
  const snapped = await framesDuring(page, null, () => page.setViewportSize({width: 1700, height: 1000}));
  for (const frame of snapped.filter(frame => frame.vw === 1700)) expect(frame.labelOpacity).toBe(1);
});

/* Negative control: with the abrupt change animated as before (the immediate
 * mark ignored), the frame check sees the cover and the premature row. */
test('negative control: the abrupt-change check fails when a snap animates the sidebar', async ({page}) => {
  await open(page, 1600);
  await page.locator('#sidebar .nav-item[data-view="settings"]:not([data-title])').click();
  await expect(page.locator('#view-settings .dp-settings-tabs [data-tab]').first()).toBeVisible();
  await page.addStyleTag({content: `@media (min-width: 901px) and (max-width: 1559px) {
    #sidebar.sidebar-settling:not(.sidebar-overlay-open) {
      transition: width 200ms cubic-bezier(.4,0,.2,1) 60ms, min-width 200ms cubic-bezier(.4,0,.2,1) 60ms; }
    #sidebar.sidebar-reflowing[data-sidebar-reflow="immediate"]:not(.sidebar-overlay-open) {
      animation: dp-sidebar-yield 200ms cubic-bezier(.4,0,.2,1) 60ms both; } }`});
  const frames = await framesDuring(page, 'settings', () => page.setViewportSize({width: 1440, height: 1000}));
  expect(frames.some(frame => frame.vw === 1440 && frame.sidebar > RAIL + 1)).toBe(true);
  expect(Math.max(...frames.map(frame => frame.copyCovered))).toBeGreaterThan(0);
});

test('the Dashboard keeps its six cards on one row through the desktop, down to 1390px, and three on one row through the tablet, down to 780px', async ({page}) => {
  await open(page, 1600);
  // The cards in the layout, in order: label, row top, edges, and the
  // strip's own edges. (Whether a label fits its card depends on the font:
  // this file blocks the web font, and each machine's fallback is its own,
  // so the fit is measured with the production font instead.)
  const strip = () => page.evaluate(() => {
    const hero = document.getElementById('dash-hero').getBoundingClientRect();
    const cards = [...document.querySelectorAll('#view-dashboard .dash-hero-stat')];
    return {hero: [hero.left, hero.right], hidden: cards.filter(card => getComputedStyle(card).display === 'none')
      .map(card => [card.getBoundingClientRect().width, card.getBoundingClientRect().height]),
    shown: cards.filter(card => getComputedStyle(card).display !== 'none').map(card => {
      const box = card.getBoundingClientRect();
      const label = card.querySelector('.dhs-label');
      return {label: label.textContent, top: Math.round(box.top), left: box.left, right: box.right};
    })};
  });
  const ALL = ['Total Downloads', 'Completed', 'Active Now', 'Processing', 'Errors', 'Total Downloaded'];
  const TABLET = ['Total Downloads', 'Completed', 'Total Downloaded'];
  for (const [width, labels] of [[1600, ALL], [EXPANDED, ALL], [COMPACT, ALL], [1440, ALL], [1390, ALL],
    [1389, TABLET], [1200, TABLET], [1000, TABLET], [901, TABLET], [900, TABLET], [800, TABLET], [780, TABLET],
    [1390, ALL], [1389, TABLET]]) {
    await resize(page, width);
    const {hero, hidden, shown} = await strip();
    expect(shown.map(card => card.label), `${width}px`).toEqual(labels);
    expect(new Set(shown.map(card => card.top)).size, `${width}px: one row`).toBe(1);
    // The row is the strip's whole width: no empty column, even gaps.
    expect(Math.abs(shown[0].left - hero[0]), `${width}px`).toBeLessThan(0.5);
    expect(Math.abs(shown[shown.length - 1].right - hero[1]), `${width}px`).toBeLessThan(0.5);
    const gaps = shown.slice(1).map((card, i) => card.left - shown[i].right);
    expect(Math.max(...gaps) - Math.min(...gaps), `${width}px`).toBeLessThan(0.5);
    // The other three are out of the layout, not merely transparent.
    expect(hidden, `${width}px`).toEqual(labels === TABLET ? [[0, 0], [0, 0], [0, 0]] : []);
  }
  // Mobile (779px and below) is its own composition: Total Downloads and
  // Completed, two equal cards on one row (fcb4e8d1).
  await resize(page, 779);
  const mobile = await strip();
  expect(mobile.shown.map(card => card.label)).toEqual(['Total Downloads', 'Completed']);
  expect(new Set(mobile.shown.map(card => card.top)).size).toBe(1);
  // Every value is still written while its card is out of the layout.
  for (const id of ['s-active', 's-processing', 's-error']) await expect(page.locator(`#${id}`)).not.toHaveText('—');
});

test('every page keeps its desktop content on both sides of the boundary', async ({page}) => {
  await open(page, EXPANDED);
  for (const width of [EXPANDED, COMPACT]) {
    await resize(page, width);
    for (const view of ['dashboard', 'torrents', 'events', 'stats', 'settings', 'help']) {
      await page.locator(`#sidebar .nav-item[data-view="${view}"]:not([data-title])`).click();
      await expect(page.locator(`#view-${view}`)).toHaveClass(/\bactive\b/);
      const facts = await page.evaluate(() => ({
        page: document.documentElement.scrollWidth - innerWidth,
        main: document.getElementById('main').scrollWidth - document.getElementById('main').clientWidth,
        controls: [...document.querySelectorAll('#topbar-actions button, #topbar-actions #runtime-speed-badge')]
          .filter(node => node.getClientRects().length).length,
      }));
      expect(facts.page, `${view} at ${width}px`).toBeLessThanOrEqual(0);
      expect(facts.main, `${view} at ${width}px`).toBeLessThanOrEqual(0);
      expect(facts.controls, `${view} at ${width}px`).toBeGreaterThan(0);
    }
  }
});

/* The master header's identity copy and its navigation, Settings or Help:
 * one row, the complete strip whenever the copy, the row gap and the strip
 * fit (the fonts this browser has decide that: this suite blocks the web
 * fonts), else the compact navigator, in the strip's own place either way
 * (headerProblems). Returns {fits, problems}. */
function header(page, view) {
  return page.evaluate(([view, headerProblems]) => {
    const h = window.__dpSectionHeader(view);
    return {fits: h.fits, problems: eval(headerProblems)(h)};
  }, [view, `(${headerProblems.toString()})`]);
}

for (const view of ['settings', 'help']) {
  test(`the ${view} master header keeps its title and complete tab strip on one row whenever they fit`, async ({page}) => {
    await open(page, 1920);
    await page.locator(`#sidebar .nav-item[data-view="${view}"]:not([data-title])`).click();
    await expect(page.locator(`#view-${view} .dp-${view}-tabs [data-tab]`).first()).toBeVisible();
    await expect(page.locator(`#view-${view} .dp-${view}-tabs [data-tab]`)).toHaveCount(view === 'settings' ? 7 : 8);
    // Wide: one row, in the accepted centred presentation.
    expect(await header(page, view)).toEqual({fits: true, problems: []});
    const centre = await page.evaluate(view => {
      const header = document.querySelector(`#view-${view} .dp-${view}-master-header`);
      const box = header.getBoundingClientRect();
      const strip = document.querySelector(`#view-${view} .dp-${view}-tabs`).getBoundingClientRect();
      const copy = document.querySelector(`#view-${view} .dp-${view}-header-copy`).getBoundingClientRect();
      // Centred while there is room; when the copy (its width is the font's) is
      // wider than its half, the strip sits right after it, the row gap apart.
      const centred = (box.left + box.right) / 2 - strip.width / 2;
      return strip.left - Math.max(centred, copy.right + parseFloat(getComputedStyle(header).columnGap));
    }, view);
    // (To within half the 16px row gap, which sits on the copy's side.)
    expect(Math.abs(centre)).toBeLessThanOrEqual(8.5);
    // Both sides of the former 1699px stacking rule, the expanded minimum, the
    // rail just below it, and the compact desktop down to 1390px (the former
    // 1180px rule lies below the desktop fit range and no longer exists).
    for (const width of [1700, 1699, 1600, EXPANDED, COMPACT, 1440, 1390]) {
      await resize(page, width);
      expect((await header(page, view)).problems, `${view} at ${width}px`).toEqual([]);
    }
    for (const theme of ['light', 'dark']) {
      await page.evaluate(light => document.body.classList.toggle('light', light), theme === 'light');
      for (const width of [EXPANDED, COMPACT]) {
        await resize(page, width);
        await page.locator(`#view-${view} .dp-${view}-master-header`).screenshot({path: `test-results/checkpoint-${view}-header-${width}-${theme}.png`});
      }
    }
    // A tab still opens its panel through its own owner.
    await resize(page, 1920);
    const second = page.locator(`#view-${view} .dp-${view}-tabs [data-tab]`).nth(1);
    await second.click();
    await expect(second).toHaveAttribute('aria-selected', 'true');
    expect(await header(page, view)).toEqual({fits: true, problems: []});
  });
}

test('negative control: the header check fails when the premature second row returns', async ({page}) => {
  await open(page, 1920);
  await page.locator('#sidebar .nav-item[data-view="settings"]:not([data-title])').click();
  await expect(page.locator('#view-settings .dp-settings-tabs [data-tab]').first()).toBeVisible();
  expect(await header(page, 'settings')).toEqual({fits: true, problems: []});
  // The former <=1699px rule: one column, the strip stretched beneath the copy.
  await page.addStyleTag({content: `#view-settings .dp-settings-master-header { display: grid; grid-template-columns: minmax(0, 1fr); }
    #view-settings :is(.dp-settings-nav-control, .dp-settings-tabs) { width: 100%; }`});
  const {problems} = await header(page, 'settings');
  expect(problems).toContain('second row');
  expect(problems).toContain('strip stretched');
});

/* Main region geometry, exactly. */
const mainGeometry = page => page.evaluate(() => ['main', 'content', 'topbar'].map(id => {
  const r = document.getElementById(id).getBoundingClientRect();
  return [r.left, r.top, r.width, r.height];
}));

// The compact rail's handle keeps clear of what the rail shows: centred where
// nothing is there; where the centre would cover a section heading (SYSTEM,
// at these heights), the nearest place 6px clear of its letters. The rail's
// own contents never move for it.
test('the handle is centred where the rail is clear, and keeps 6px from a section heading it would cover', async ({page}) => {
  await open(page, 1100, {height: 900});
  const handleAt = () => page.evaluate(() => {
    const sidebar = document.getElementById('sidebar');
    const s = sidebar.getBoundingClientRect(), h = document.getElementById('sidebar-handle').getBoundingClientRect();
    const letters = [...sidebar.querySelectorAll(':scope > nav .nav-group')].map(node => {
      const range = document.createRange();
      range.selectNodeContents(node);
      return range.getBoundingClientRect();
    }).filter(q => q.right > h.left && q.left < h.right);
    return {offset: (h.top + h.bottom) / 2 - s.top - sidebar.clientHeight / 2,
      clearance: Math.min(...letters.map(q => Math.max(q.top - h.bottom, h.top - q.bottom))), edge: s.right - h.right};
  });
  const rested = () => page.waitForFunction(() => document.getElementById('sidebar-handle').getAnimations().length === 0);
  const rail = () => page.evaluate(() => [...document.querySelectorAll('#sidebar > .logo, #sidebar > nav > *, #sidebar-bottom-stack')]
    .map(node => { const r = node.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; }));
  for (const height of [640, 900, 1000]) {
    await resize(page, 1100, height);
    await rested();
    const at = await handleAt();
    expect(Math.abs(at.offset), `${height}px: centred`).toBeLessThan(0.5);
    expect(at.clearance, `${height}px`).toBeGreaterThanOrEqual(5.5);
  }
  for (const height of [700, 740, 780, 820]) {
    await resize(page, 1100, height);
    await rested();
    const at = await handleAt();
    expect(Math.abs(at.offset), `${height}px: moved off the centre`).toBeGreaterThan(0.5);
    expect(at.clearance, `${height}px: clear of the heading`).toBeGreaterThanOrEqual(5.5);
    expect(at.clearance, `${height}px: the nearest clear place`).toBeLessThan(7);
    expect(Math.abs(at.edge - (await page.locator('#sidebar').evaluate(n => parseFloat(getComputedStyle(n).borderRightWidth)))), `${height}px: on the edge`).toBeLessThan(0.5);
    // The rail is where it is with the handle at its centre.
    const placed = await rail();
    await page.locator('#sidebar-handle').evaluate(node => node.style.setProperty('top', '50%', 'important'));
    expect(await rail(), `${height}px: the rail does not move`).toEqual(placed);
    await page.locator('#sidebar-handle').evaluate(node => node.style.removeProperty('top'));
  }
});

test('the handle opens the same sidebar above the page without moving the page, and every dismissal closes it', async ({page}) => {
  await open(page, 1440);
  const handle = page.locator('#sidebar-handle');
  const border = await page.locator('#sidebar').evaluate(node => parseFloat(getComputedStyle(node).borderRightWidth));
  const attached = async () => {
    const [h, s] = [await box(page, '#sidebar-handle'), await box(page, '#sidebar')];
    expect(Math.abs(h.right - (s.right - border))).toBeLessThan(0.5);            // on the right edge, against its border
    expect(Math.abs((h.top + h.bottom) / 2 - (s.top + s.bottom) / 2)).toBeLessThan(0.5);   // at mid-height
    return s.width;
  };
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
  await expect(handle).toHaveAccessibleName('Expand sidebar');
  await expect(handle).toHaveAttribute('aria-controls', 'sidebar');
  expect(await attached()).toBe(RAIL);
  const before = await mainGeometry(page);
  const chevron = () => handle.locator('svg').evaluate(svg => getComputedStyle(svg).transform);

  const openIt = async () => {
    await handle.click();
    await expect(handle).toHaveAttribute('aria-expanded', 'true');
    // The handle follows the edge while it moves.
    const moving = await page.evaluate(border => new Promise(resolve => requestAnimationFrame(() => {
      const h = document.getElementById('sidebar-handle').getBoundingClientRect();
      const s = document.getElementById('sidebar').getBoundingClientRect();
      resolve(Math.abs(h.right - (s.right - border)));
    })), border);
    expect(moving).toBeLessThan(0.5);
    await settledShell(page);
    expect(await attached()).toBe(FULL);
    expect(await mainGeometry(page)).toEqual(before);
  };

  const flat = await chevron();
  await openIt();
  expect(await chevron()).not.toBe(flat);
  await expect(handle).toHaveAccessibleName('Collapse sidebar');
  await expect(page.locator('#sidebar .nav-item[data-view="dashboard"] .nav-label')).toHaveCSS('opacity', '1');
  await expect(page.locator('#sidebar .logo-text')).toHaveCSS('opacity', '1');
  await expect(page.locator('#sidebar .dp-provider-status-heading')).toHaveCSS('opacity', '1');
  await expect(page.locator('#sidebar')).toHaveCount(1);
  await expect(page.locator('#provider-status-list')).toHaveCount(1);
  await page.screenshot({path: 'test-results/checkpoint-sidebar-overlay-dark.png'});

  // The handle again: closed, focus stays on it.
  await handle.click();
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
  await expect(handle).toBeFocused();
  await settledShell(page);
  expect(await attached()).toBe(RAIL);
  expect(await chevron()).toBe(flat);
  expect(await mainGeometry(page)).toEqual(before);

  // Escape: closed, focus returned to the handle.
  await openIt();
  await page.locator('#sidebar .nav-item[data-view="stats"]').focus();
  await page.keyboard.press('Escape');
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
  await expect(handle).toBeFocused();
  await settledShell(page);

  // A press outside the sidebar: on the top bar beside the page's title, where nothing acts,
  // so the press's only effect is the dismissal whatever the page shows (the click goes on to
  // what is beneath, as a light dismissal's does).
  await openIt();
  const bar = await box(page, '#topbar');
  const outside = {x: 900, y: (bar.top + bar.bottom) / 2};
  expect(await page.evaluate(({x, y}) => { const node = document.elementFromPoint(x, y);
    return Boolean(node?.closest('#topbar')) && !node.closest('button, a, input, select, textarea, [data-dp-click], [role="button"], [tabindex]'); }, outside),
  'the press lands on the top bar, on nothing that acts').toBe(true);
  await page.mouse.click(outside.x, outside.y);
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
  await settledShell(page);

  // Choosing a page: navigated, and closed.
  await openIt();
  await page.locator('#sidebar .nav-item[data-view="stats"]').click();
  await expect(page.locator('#view-stats')).toHaveClass(/\bactive\b/);
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
  await settledShell(page);
  expect(await attached()).toBe(RAIL);

  // Keyboard: the handle is a button.
  await handle.focus();
  await page.keyboard.press('Enter');
  await expect(handle).toHaveAttribute('aria-expanded', 'true');
  await page.keyboard.press('Space');
  await expect(handle).toHaveAttribute('aria-expanded', 'false');
});

test('only the open overlay floats: a soft two-part shadow falls to the right into the page, over the sidebar\'s own separation, and every other sidebar keeps its own', async ({page}) => {
  const shadow = () => page.locator('#sidebar').evaluate(node => getComputedStyle(node).boxShadow);
  // Each layer as [x, y, blur, spread] in px.
  const layers = value => value === 'none' ? [] : value.split(/,(?![^(]*\))/).map(layer =>
    layer.replace(/rgba?\([^)]*\)/, '').trim().split(/\s+/).map(parseFloat));
  for (const light of [false, true]) {
    await open(page, 1440);
    if (light) await page.evaluate(() => window.toggleTheme());
    await settledShell(page);
    const closed = await shadow();
    await page.locator('#sidebar-handle').click();
    await settledShell(page);
    const raised = await shadow();
    const floating = layers(raised);
    // A concentrated separation at the edge and a wide, gradual falloff, both
    // to the right only -- over the sidebar's own separation, kept beneath.
    expect(layers(closed).length, `${light ? 'light' : 'dark'} docked separation`).toBeGreaterThan(0);
    expect(floating, `${light ? 'light' : 'dark'} overlay shadow`).toHaveLength(2 + layers(closed).length);
    expect(raised.endsWith(`, ${closed}`), `${light ? 'light' : 'dark'}: the separation beneath the elevation`).toBe(true);
    const [near, wide] = floating;
    expect(near[0] > 0 && near[0] <= 6 && near[1] === 0 && near[2] <= 12).toBe(true);
    expect(wide[0] > near[0] && wide[1] === 0 && wide[2] >= 48 && wide[2] > near[2]).toBe(true);
    // Closed again: exactly the shadow it had, nothing left behind.
    await page.locator('#sidebar-handle').click();
    await settledShell(page);
    expect(await shadow()).toBe(closed);
    // The persistent sidebar has no overlay state and keeps the docked shadow.
    await resize(page, EXPANDED);
    expect(await page.locator('#sidebar').evaluate(node => node.classList.contains('sidebar-overlay-open'))).toBe(false);
    expect(await shadow()).toBe(closed);
  }
});

/* The sidebar's separation from the page: one restrained shadow along its
 * right edge in every desktop and tablet presentation -- the full sidebar,
 * the rail, beneath the overlay's own elevation -- the same on both sides of
 * 1560px, so it is drawn in every frame of the change, never dropped; the
 * handheld drawer keeps its own. Dark and light. */
test('the sidebar keeps its separation shadow in every presentation and every frame across 1560px; below 780px there is none', async ({page}) => {
  const shadow = () => page.locator('#sidebar').evaluate(node => getComputedStyle(node).boxShadow);
  // Each layer as [x, y, blur, spread] in px.
  const layers = value => value === 'none' ? [] : value.split(/,(?![^(]*\))/).map(layer =>
    layer.replace(/rgba?\([^)]*\)/, '').trim().split(/\s+/).map(parseFloat));
  for (const light of [false, true]) {
    const theme = light ? 'light' : 'dark';
    await open(page, 1600);
    if (light) await page.evaluate(() => window.toggleTheme());
    await settledShell(page);
    // Docked, full width: a separation to the right only.
    const separation = await shadow();
    const parts = layers(separation);
    expect(parts.length, `${theme} docked`).toBeGreaterThan(0);
    expect(parts.every(([x, y, blur]) => x > 0 && y === 0 && blur > 0), `${theme} docked: to the right`).toBe(true);
    // The persistent change both ways, dragged and abrupt: drawn in every frame.
    for (const act of [() => drag(page, 1600, 1480, 8), () => drag(page, 1480, 1600, 8),
      () => page.setViewportSize({width: 1440, height: 1000}), () => page.setViewportSize({width: 1600, height: 1000})]) {
      const frames = await framesDuring(page, null, act);
      expect(frames.length, theme).toBeGreaterThan(3);
      expect([...new Set(frames.map(frame => frame.shadow))], `${theme}: the separation in every frame`).toEqual([separation]);
    }
    // The rail, the overlay over it, and the rail again.
    await resize(page, 1440);
    expect(await shadow(), `${theme} rail`).toBe(separation);
    await page.locator('#sidebar-handle').click();
    await settledShell(page);
    expect((await shadow()).endsWith(`, ${separation}`), `${theme} overlay`).toBe(true);
    await page.locator('#sidebar-handle').click();
    await settledShell(page);
    expect(await shadow(), `${theme} rail again`).toBe(separation);
    for (const width of [1600, 1440]) {
      await resize(page, width);
      await page.screenshot({path: `test-results/checkpoint-sidebar-separation-${theme}-${width}.png`, clip: {x: 0, y: 100, width: 320, height: 260}});
    }
    // Handheld: no sidebar, so nothing is cast into the page.
    await resize(page, 600);
    expect(await shadow(), `${theme} handheld`).toBe('none');
  }
});

test('leaving the compact range clears the overlay: narrow, wide, narrow leaves one closed sidebar', async ({page}) => {
  await open(page, 1440);
  await page.locator('#sidebar-handle').click();
  await expect(page.locator('#sidebar')).toHaveClass(/sidebar-overlay-open/);
  await resize(page, 1600);
  await expect(page.locator('#sidebar')).not.toHaveClass(/sidebar-overlay-open/);
  await expect(page.locator('#sidebar-handle')).toHaveAttribute('aria-expanded', 'false');
  expect((await box(page, '#main')).left).toBe(FULL);
  await resize(page, 1440);
  await expect(page.locator('#sidebar')).not.toHaveClass(/sidebar-overlay-open|open/);
  expect(await railProblems(page)).toEqual([]);
});

test('negative control: the overlay invariant fails if the overlay takes the page\'s width', async ({page}) => {
  await open(page, 1440);
  const before = await mainGeometry(page);
  await page.addStyleTag({content: '#sidebar.sidebar-overlay-open { margin-right: 0 !important; transition: none !important; }'});
  await page.locator('#sidebar-handle').click();
  await settledShell(page);
  const after = await mainGeometry(page);
  expect(after).not.toEqual(before);
  expect(after[0][2]).toBe(before[0][2] - (FULL - RAIL));
});

test('the rail names what it no longer writes with DP tooltips and stable accessible names, never native titles', async ({page}) => {
  await open(page, 1440);
  await expect(page.locator('#sidebar [title]')).toHaveCount(0);
  const tooltip = page.locator('#dp-tooltip');
  await page.locator('#sidebar .nav-item[data-view="torrents"]').hover();
  await expect(tooltip).toHaveText('Downloads');
  await expect(tooltip).toBeVisible();
  // Keyboard focus shows it at once.
  await page.mouse.move(900, 600);
  await expect(tooltip).toBeHidden();
  await page.locator('#sidebar .nav-item[data-view="dashboard"]').focus();
  await page.keyboard.press('Tab');
  await expect(tooltip).toHaveText('Downloads');
  await page.keyboard.press('Escape');

  // Provider Status as indicators, from real canonical metadata: a premium
  // tier with an unhealthy member, and a general tier.
  await page.evaluate(() => {
    settingsData = {...(settingsData || {}), integrations: {
      alldebrid: {enabled: true, kind: 'provider', configured: true, presentation: {status_name: 'AllDebrid', premium: true,
        static_status: 'healthy', display_order: 10, status_tier: 'premium_service', status_tier_label: 'Premium Services'}},
      torbox: {enabled: true, kind: 'provider', configured: true, presentation: {status_name: 'TorBox', premium: true,
        static_status: 'unhealthy', display_order: 20, status_tier: 'premium_service', status_tier_label: 'Premium Services'}},
      general_http: {enabled: true, kind: 'provider', configured: true, presentation: {status_name: 'HTTP(S)', premium: false,
        static_status: 'healthy', display_order: 910, status_group: 'direct_sources', status_group_label: 'Network Sources',
        status_tier: 'general_family', status_tier_label: 'Standard Services'}},
    }};
  });
  await page.evaluate(() => window.DPProviderStatus.refresh());
  const tiers = page.locator('#provider-status-list .dp-provider-status-tier');
  await expect(tiers).toHaveCount(2);
  const torbox = page.locator('#provider-status-list [data-provider-id="torbox"]');
  await expect(torbox.locator('.dot')).toHaveClass(/\berror\b/);
  await expect(torbox.locator('.dot')).toHaveAccessibleName('Unhealthy');
  await expect(torbox.locator('.dp-provider-status-name')).toHaveText('TorBox');
  await expect(torbox.locator('.dp-provider-status-name')).toHaveCSS('opacity', '0');
  const layout = await page.evaluate(() => {
    const list = [...document.querySelectorAll('#provider-status-list .dp-provider-status-tier')];
    const footer = document.querySelector('#sidebar .sidebar-footer').getBoundingClientRect();
    return {
      dots: list.map(tier => tier.querySelectorAll('.dot').length),
      separators: list.map(tier => getComputedStyle(tier).borderTopStyle),
      inside: [...document.querySelectorAll('#provider-status-list .dot')].every(dot => {
        const r = dot.getBoundingClientRect();
        return r.left >= footer.left && r.right <= footer.right;
      }),
      headingsShown: list.some(tier => getComputedStyle(tier.querySelector('.dp-provider-status-tier-label')).opacity !== '0'),
    };
  });
  expect(layout).toEqual({dots: [2, 1], separators: ['none', 'solid'], inside: true, headingsShown: false});
  await torbox.hover();
  await expect(tooltip).toHaveText('TorBox: Unhealthy');
  await page.locator('#provider-status-list [data-provider-group="direct_sources"] .conn-row').hover();
  await expect(tooltip).toHaveText('Network Sources: Healthy');

  // No general tier: no separator is left behind.
  await page.evaluate(() => { delete settingsData.integrations.general_http; return window.DPProviderStatus.refresh(); });
  await expect(tiers).toHaveCount(1);
  expect(await tiers.first().evaluate(tier => getComputedStyle(tier).borderTopStyle)).toBe('none');

  // The crown alone for a premium account, its account in the tooltip.
  await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:provider-status', {detail: {entries: [
    {id: 'alldebrid', name: 'AllDebrid', state: 'healthy', status: {account: {service_class: 'premium', entitlement: 'ready',
      plan: 'Premium', expires_at: Date.now() / 1000 + 82.5 * 86400}}}]}})));
  const crown = page.locator('#premium-row');
  await expect(crown).toBeVisible();
  await expect(page.locator('#lbl-premium')).toHaveCSS('opacity', '0');
  await crown.hover();
  await expect(tooltip).toContainText('AllDebrid Premium until');
  await expect(tooltip).toContainText('(83 days remaining)');

  // An aria2 or DB exception stays visible as its indicator.
  await page.evaluate(() => setDot('aria2', 'error', 'aria2: offline'));
  const aria2 = page.locator('#sidebar .conn-row:has(#dot-aria2)');
  await expect(aria2).toBeVisible();
  await aria2.hover();
  await expect(tooltip).toHaveText('aria2: offline');
  await page.screenshot({path: 'test-results/checkpoint-sidebar-compact-dark.png'});
  await page.evaluate(() => document.body.classList.add('light'));
  await page.screenshot({path: 'test-results/checkpoint-sidebar-compact-light.png'});

  // With the full sidebar the written labels speak for themselves: no tooltip.
  await page.evaluate(() => document.body.classList.remove('light'));
  await resize(page, 1600);
  await page.mouse.move(900, 600);
  await page.locator('#sidebar .nav-item[data-view="torrents"]').hover();
  await page.waitForTimeout(700);                 // past the tooltip owner's 450 ms hover delay
  await expect(tooltip).toBeHidden();
});

test('below 780px the sidebar gives way to the handheld dock and never takes the desktop handle or overlay', async ({page}) => {
  await open(page, 600, {height: 900});
  await expect(page.locator('#sidebar')).toBeHidden();
  await expect(page.locator('#sidebar-handle')).toBeHidden();
  await expect(page.locator('#shell-dock')).toBeVisible();
  await expect(page.locator('#mobile-menu-btn, #mobile-overlay')).toHaveCount(0);
  expect(await page.evaluate(() => typeof window.toggleSidebar)).toBe('undefined');
  // The desktop overlay cannot be forced open below the desktop range.
  await page.evaluate(() => setSidebarOverlay(true));
  await expect(page.locator('#sidebar')).not.toHaveClass(/sidebar-overlay-open/);
});

/* Statistics: the same chart instance takes its settled container's size
 * across both directions of the persistent change, its data unchanged. */
test('the Statistics chart follows the sidebar transition in both directions without being rebuilt', async ({page}) => {
  await page.route('**/api/events/stream', () => {});
  await page.route(url => url.pathname === '/api/stats/detail', route => route.fulfill({status: 200, contentType: 'application/json',
    body: JSON.stringify({period: '7d', totals: {torrent_total: 9, completed_count: 7, partial_total: 1, success_rate_pct: 78, completed_size: 0},
      torrent_status: [{status: 'completed', count: 7}], file_status: [{status: 'completed', count: 7}],
      event_levels: [{level: 'info', count: 3}], transfer_methods: [{method: 'Debrid', count: 7}],
      daily_completions: [0, 1, 2, 3, 4, 5, 6].map(i => ({date: `2026-10-${String(17 + i).padStart(2, '0')}`, count: i + 1,
        premium: i, network: 1, unattributed: 0}))})}));
  await open(page, 1600);
  await page.waitForFunction(() => window.DPStatisticsLifecycle && typeof Chart !== 'undefined');
  await page.locator('#sidebar .nav-item[data-view="stats"]').click();
  const settledChart = () => page.waitForFunction(() => { const chart = document.getElementById('daily-chart')?._ci;
    return chart && !Chart.animator.running(chart) && chart.data.labels.length === 7; });
  await settledChart();
  await page.evaluate(() => { window.__chart = document.getElementById('daily-chart')._ci; });
  const fit = () => page.evaluate(() => {
    const chart = document.getElementById('daily-chart')._ci;
    const parent = chart.canvas.parentElement;
    const style = getComputedStyle(parent);
    const inner = parent.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
    return {same: chart === window.__chart, labels: chart.data.labels.length,
      data: chart.data.datasets.map(set => set.data.join()).join('|'), gap: Math.abs(chart.width - inner)};
  });
  const start = await fit();
  expect(start.gap).toBeLessThan(1);
  // Expanded -> compact (the page gains the 168px the rail gives back) -> expanded.
  for (const width of [COMPACT, 1600]) {
    await resize(page, width);
    await expect.poll(async () => (await fit()).gap).toBeLessThan(1);
    expect(await fit()).toEqual({...start, gap: expect.any(Number)});
  }
});

test('negative control: an unresized chart fails the Statistics fit check', async ({page}) => {
  await page.route('**/api/events/stream', () => {});
  await open(page, 1600);
  await page.waitForFunction(() => window.DPStatisticsLifecycle && typeof Chart !== 'undefined');
  await page.locator('#sidebar .nav-item[data-view="stats"]').click();
  await page.waitForFunction(() => document.getElementById('daily-chart')?._ci);
  // A chart whose resize never happens (the defect the positive case excludes).
  await page.evaluate(() => { const chart = document.getElementById('daily-chart')._ci; chart.resize = chart._resize = () => {}; });
  const before = await page.evaluate(() => document.getElementById('daily-chart')._ci.width);
  await resize(page, COMPACT);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const after = await page.evaluate(() => {
    const chart = document.getElementById('daily-chart')._ci;
    return {width: chart.width, parent: chart.canvas.parentElement.clientWidth};
  });
  expect(after.width).toBe(before);
  expect(Math.abs(after.parent - after.width)).toBeGreaterThan(50);
});

/* DP 1.0.14 sidebar magnification. The sidebar's contents magnify with the
 * page until the brand, every navigation entry, Provider Status and the
 * session controls would no longer fit its height together; from there the
 * crown section yields first and only then the contents stop magnifying --
 * the sidebar never overlaps itself, never scrolls its navigation and keeps
 * its width, and the page goes on zooming. The heights are the CSS viewports
 * of browser zoom on ordinary desktops (1600x900 at 133%, 1920x1080 and
 * 1600x900 at 200%); the Admin's six destinations, two premium accounts under
 * the crown and a degraded provider make the recorded composition. */
const AUTH_BASE = process.env.DP_AUTH_BASE_URL;
const adminSession = require('./acl-admin-session');

async function signedInAdmin(browser) {
  const context = await browser.newContext({baseURL: AUTH_BASE, viewport: {width: 1440, height: 900},
    storageState: adminSession.get() || undefined, reducedMotion: 'reduce'});
  const page = await context.newPage();
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  if (adminSession.get()) await page.goto('/');
  else {
    await page.goto('/login');
    await page.locator('#username').fill('browser');
    await page.locator('#password').fill('browser-secret');
    await page.locator('button[type="submit"]').click();
    await expect(page).not.toHaveURL(/\/login/);
    adminSession.remember(await context.storageState());
  }
  await expect(page.locator('#sidebar-auth-row .dp-sidebar-profile')).toBeAttached();
  return {context, page};
}

async function recordedProviderStatus(page) {
  const expires = Math.floor(Date.now() / 1000) + 60 * 86400;
  const account = functional => ({state: 'healthy', account: {entitlement: 'ready', service_class: 'premium',
    functional, plan: 'Premium', request_types: [], expires_at: expires}});
  const statuses = {alldebrid: account('usable'), realdebrid: account('usable'), torbox: account('degraded')};
  await page.route(url => url.pathname.startsWith('/api/integration-status/'), route => {
    const id = new URL(route.request().url()).pathname.split('/').pop();
    return statuses[id] ? route.fulfill({json: statuses[id]}) : route.continue();
  });
  await page.evaluate(ids => {
    const integrations = structuredClone(settingsData.integrations);
    for (const id of ids) Object.assign(integrations[id], {enabled: true, configured: true, verified: true, verification_applicable: true});
    settingsData = {...settingsData, integrations};
  }, Object.keys(statuses));
  await page.evaluate(() => window.DPProviderStatus.refresh());
  await expect(page.locator('#premium-row .dp-provider-premium-account')).toHaveCount(2);
}

// Every control the sidebar offers, read from the rendered page.
const sidebarFit = page => page.evaluate(() => {
  const sidebar = document.getElementById('sidebar');
  const nav = sidebar.querySelector(':scope > nav');
  const stack = document.getElementById('sidebar-bottom-stack');
  const shown = node => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden';
  const reach = node => {
    const r = node.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + Math.min(r.width / 2, 24), r.top + r.height / 2);
    return {top: r.top, bottom: r.bottom, centre: r.left + r.width / 2, reached: !!hit && node.contains(hit)};
  };
  const items = [...nav.querySelectorAll('.nav-item')].filter(shown);
  const dots = [...sidebar.querySelectorAll('.sidebar-footer .dp-provider-status-list .conn-row .dot')].filter(shown);
  const controls = [...items, ...dots, sidebar.querySelector('.dp-sidebar-logout'), sidebar.querySelector('.dp-sidebar-profile')];
  const stackTop = stack.getBoundingClientRect().top;
  return {
    width: sidebar.getBoundingClientRect().width,
    entries: items.map(item => item.dataset.tooltip),
    icons: items.map(item => { const r = item.querySelector('.icon').getBoundingClientRect(); return Math.round((r.left + r.width / 2) * 10) / 10; }),
    unreached: controls.filter(node => !node || !reach(node).reached).map(node => node?.getAttribute('data-tooltip') || node?.className),
    outside: controls.filter(node => { const r = node.getBoundingClientRect(); return r.top < 0 || r.bottom > innerHeight + 0.5; }).length,
    underStack: items.filter(item => item.getBoundingClientRect().bottom > stackTop + 0.5).length,
    navScrolls: nav.scrollHeight > nav.clientHeight + 1,
    crown: shown(document.getElementById('premium-row')),
    scaled: sidebar.style.getPropertyValue('--dp-sidebar-scale') !== '',
  };
});

test('the sidebar stops magnifying at its height: every destination, indicator and session control at once, never overlapping or scrolling', async ({browser}) => {
  expect(AUTH_BASE, 'DP_AUTH_BASE_URL must be provided by browser CI').toBeTruthy();
  const {context, page} = await signedInAdmin(browser);
  try {
    await recordedProviderStatus(page);
    const at = async (width, height, overlay = false) => {
      await page.setViewportSize({width, height});
      await page.evaluate(open => setSidebarOverlay(open), overlay);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      return sidebarFit(page);
    };
    const roomy = await at(1440, 900);
    expect(roomy).toMatchObject({width: RAIL, unreached: [], outside: 0, underStack: 0, navScrolls: false, crown: true, scaled: false});
    expect(roomy.entries).toEqual(['Dashboard', 'Downloads', 'Activity Log', 'Statistics', 'Settings', 'Help & License']);
    for (const [width, height] of [[1203, 676], [960, 540], [800, 450]]) {
      for (const overlay of [false, true]) {
        const fit = await at(width, height, overlay);
        const where = `${width}x${height}${overlay ? ' overlay' : ''}`;
        expect(fit, where).toMatchObject({width: overlay ? FULL : RAIL, entries: roomy.entries, unreached: [], outside: 0,
          underStack: 0, navScrolls: false, crown: false});
        // The icon rail stays where it is, scaled or not: every icon's centre.
        if (!overlay) for (const [i, centre] of fit.icons.entries()) expect(Math.abs(centre - roomy.icons[i]), where).toBeLessThan(0.75);
      }
    }
    expect((await at(800, 450)).scaled).toBe(true);
    // Room again: the crown section returns and the contents are full size.
    expect(await at(1440, 900)).toMatchObject({crown: true, scaled: false, unreached: [], navScrolls: false});
  } finally {
    await context.close();
  }
});
