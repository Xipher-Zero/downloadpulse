// A transfer's files (ui-transfer-files.js): the chevron after a multi-file
// transfer's name and the read-only list it opens, floating beside that name.
// One contract, run on both tables that draw it. Mocked rows and answers.
const { test, expect } = require('@playwright/test');
const { showLocale } = require('./locale-ready');

const STATES = [['completed', 100], ['downloading', 40], ['waiting_for_retry', 0], ['queued', 0], ['requires_attention', 12],
  ['downloading', null]];
const RETRY_AT = 1900000000;
const LONG = 'A.very.long.file.name.' + 'segment.'.repeat(30) + 'mkv';
const row = (id, files, extra = {}) => ({
  id, name: `Transfer ${id}`, display_name: `Transfer ${id}`, status: 'downloading', presentation_status: 'downloading',
  presentation_label: 'Downloading', presentation_badge_status: 'downloading', progress: 40, size_bytes: 4096, source: 'manual',
  hash: '', label: '', created_at: '2026-12-06T00:00:00Z', current_source_identity: {kind: 'link'}, providers: [],
  historical_providers: [], delivering_provider_ids: [], input_required: null, queue_member: true, queue_position: id,
  actual_file_count: files, ...extra});
const file = (transfer, index) => {
  const [status, progress] = STATES[index % STATES.length];
  return {id: transfer * 10000 + index, filename: index === 1 ? LONG : `file-${transfer}-${index}.bin`, status,
    presentation_status: status, presentation_label: status, presentation_badge_status: status, quiescence_reason: null,
    presentation_error_category: status === 'waiting_for_retry' ? 'rate_limited' : null,
    presentation_retry_at: status === 'waiting_for_retry' ? RETRY_AT : null,
    progress, active_execution_progress: null, active_execution_basis: null};
};

const SURFACES = [
  {name: 'Downloads', body: 't-tbody', view: 'torrents', reload: () => loadTorrents()},
  {name: 'Download Activity', body: 'dash-tbody', view: 'dashboard', reload: () => loadRecent()},
];

// What each STATES status means for one file, as Details says it
// (details-file-status-explained.spec.js reads the same sentences there).
const SAYS = {
  exhausted: 'Automatic recovery attempts exhausted. Manual intervention is required.',
  completed: 'This file has finished downloading.',
};

async function open(page, surface, rows) {
  const state = {rows, reads: [], details: 0, delay: 0, fail: false, first: {}, far: null, live: 0, most: 0};
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname === '/api/setup/state', route => route.fulfill({json: {
    initial: {complete: true, phase: 'finished', administrator: 'none'}, rerun: null, development_build: false,
    setup_preview: false, desktop: false, download_folder_chosen: true, suggested_download_folder: null}}));
  // The page's own live stream stays quiet: a test sends the page's events itself.
  await page.route(url => url.pathname === '/api/events/stream', route => route.abort());
  await page.route(url => url.pathname === '/api/torrents', route =>
    route.fulfill({json: {items: state.rows, total: state.rows.length}}));
  await page.route(url => /^\/api\/torrents\/\d+$/.test(url.pathname), route => { state.details += 1; return route.abort(); });
  await page.route(url => /^\/api\/torrents\/\d+\/files$/.test(url.pathname), async route => {
    const url = new URL(route.request().url());
    const id = Number(url.pathname.split('/')[3]), offset = Number(url.searchParams.get('offset'));
    const limit = Number(url.searchParams.get('limit'));
    state.reads.push({id, offset, limit, at: Date.now()});
    state.most = Math.max(state.most, ++state.live);
    if (state.delay) await new Promise(resolve => setTimeout(resolve, state.delay));
    state.live -= 1;
    if (state.fail) return route.fulfill({status: state.fail, json: {detail: 'refused'}}).catch(() => {});
    const total = state.rows.find(item => item.id === id)?.actual_file_count || 0;
    const files = Array.from({length: Math.max(0, Math.min(limit, total - offset))}, (_, index) => file(id, offset + index));
    if (files[0] && state.first[id]) Object.assign(files[0], state.first[id]);
    if (state.far && files[state.far.index - offset]) Object.assign(files[state.far.index - offset], state.far.fields);
    return route.fulfill({json: {total, offset, files}}).catch(() => {});
  });
  await page.goto('/');
  if (surface.view !== 'dashboard') {
    await page.evaluate(view => nav(document.querySelector(`#sidebar .nav-item[data-view="${view}"]`)), surface.view);
  }
  await page.evaluate(surface.reload);
  await expect(page.locator(`#${surface.body} tr[data-torrent-id="${rows[0].id}"]`)).toBeVisible();
  return {state, errors};
}

for (const surface of SURFACES) {
  const chevron = (page, id) => page.locator(`#${surface.body} tr[data-torrent-id="${id}"] .dp-files-toggle`);
  const panel = page => page.locator('.dp-files-menu');
  const region = page => panel(page).locator('.dp-files');
  const items = page => panel(page).locator('li');
  // Everything the panel must leave as it is: each row's place and size, their order, what is
  // selected, and how far the page and the table are scrolled.
  const underneath = page => page.evaluate(id => {
    const body = document.getElementById(id), table = body.closest('table'), scrolled = [];
    for (let node = table; node; node = node.parentElement) scrolled.push(node.scrollTop);
    const at = node => { const box = node.getBoundingClientRect(); return [box.left, box.top, box.width, box.height]; };
    return {rows: [...body.children].map(row => [row.dataset.torrentId, ...at(row)]), table: at(table), scrolled,
      selected: [...body.querySelectorAll('input:checked')].map(box => box.dataset.id)};
  }, surface.body);
  // The panel is whole inside the window and touches neither its transfer's chevron nor leaves its side.
  // In the browser's next frame, which tells the page of a resize before it is painted. Null once the list has closed.
  const placed = (page, id) => page.evaluate(([body, id]) => new Promise(resolve => requestAnimationFrame(resolve)).then(() => {
    const menu = document.querySelector('.dp-files-menu');
    if (!menu) return null;
    const box = menu.getBoundingClientRect();
    const at = document.querySelector(`#${body} tr[data-torrent-id="${id}"] .dp-files-toggle`).getBoundingClientRect();
    return {inside: box.left >= 0 && box.top >= 0 && box.right <= innerWidth && box.bottom <= innerHeight,
      side: Math.abs(box.top - at.bottom) <= 5 ? 'below' : Math.abs(at.top - box.bottom) <= 5 ? 'above' : 'apart'};
  }), [surface.body, id]);
  const shot = async (page, name) => {
    if (process.env.DP_EVIDENCE_DIR) await page.screenshot({path: `${process.env.DP_EVIDENCE_DIR}/${surface.body}-${name}.png`});
  };

  test(`${surface.name}: a multi-file transfer opens its files beside its name, read-only, moving nothing`, async ({page}) => {
    await page.setViewportSize({width: 1440, height: 1400});   // room below, in either table
    // Three links to one file are one file.
    const {state, errors} = await open(page, surface, [row(1, 20), row(4, 1), row(3, 1, {link_count: 3}), row(2, 2)]);
    await expect(chevron(page, 1)).toHaveAccessibleName('Files (20)');
    await expect(chevron(page, 3)).toHaveCount(0);
    const before = await underneath(page);
    expect(before.rows.map(item => item[0])).toEqual(['1', '4', '3', '2']);
    expect(before.rows[0][4]).toBe(before.rows[1][4]);         // the chevron makes no row taller
    expect(state.reads).toEqual([]);                           // closed, nothing is asked

    await chevron(page, 1).click();
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'true');
    await expect(region(page)).toHaveAccessibleName('Files (20)');
    await expect(items(page)).toHaveCount(20);
    expect(await chevron(page, 1).getAttribute('aria-controls')).toBe(await panel(page).getAttribute('id'));
    // Beside its own name, outside the table; nothing to press in it, Details not opened; nothing behind it moved.
    expect(await placed(page, 1)).toEqual({inside: true, side: 'below'});
    await expect(page.locator(`#${surface.body} .dp-files`)).toHaveCount(0);
    await expect(panel(page).locator('button,a,input,select')).toHaveCount(0);
    await expect(region(page)).toBeFocused();
    await items(page).first().click();
    expect(state.details).toBe(0);
    expect(await underneath(page)).toEqual(before);
    // Each file's own facts; an unknown stays unknown.
    await expect(items(page).nth(0)).toContainText('100%');
    await expect(items(page).nth(0).locator('.badge')).toHaveAttribute('data-dp-status', 'completed');
    await expect(items(page).nth(2).locator('.badge')).toHaveAttribute('data-dp-status', 'waiting_for_retry');
    await expect(items(page).nth(5).locator('.prog-pct')).toHaveText('—');
    // A waiting file says what it waits out and until when, whole within its row; no other file says anything.
    const when = await page.evaluate(at => window.downloadsDateLabel(new Date(at * 1000).toISOString()), RETRY_AT);
    const reason = items(page).nth(2).locator('[data-dp-status-reason]');
    await expect(reason).toHaveText(`Rate Limited · next attempt: ${when}`);
    await expect(items(page).nth(3).locator('[data-dp-status-reason]')).toHaveCount(0);
    const [line, own] = await Promise.all([reason.boundingBox(), items(page).nth(2).boundingBox()]);
    expect(line.y >= own.y && line.y + line.height <= own.y + own.height).toBe(true);
    // A long name stays in its own column.
    const [name, status, box] = await Promise.all([items(page).nth(1).locator('.dp-files-name').boundingBox(),
      items(page).nth(1).locator('.dp-files-status').boundingBox(), region(page).boundingBox()]);
    expect(name.x + name.width).toBeLessThan(status.x);
    expect(status.x + status.width).toBeLessThanOrEqual(box.x + box.width);
    expect(box.height).toBeLessThanOrEqual(326);
    await shot(page, 'open-1440');

    // A refresh of the rows keeps it open, where it was scrolled to, with its focus.
    await region(page).focus();
    await region(page).evaluate(node => { node.scrollTop = 200; });
    await page.evaluate(surface.reload);
    await expect(items(page)).toHaveCount(20);
    expect(await region(page).evaluate(node => [node.scrollTop, document.activeElement === node])).toEqual([200, true]);

    expect(await underneath(page)).toEqual(before);

    // Its own chevron closes it; another's opens that one alone, and Escape gives focus back to it.
    await chevron(page, 1).click();
    await expect(panel(page)).toHaveCount(0);
    await expect(chevron(page, 1)).toBeFocused();
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(2);
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(20);
    await expect(panel(page)).toHaveCount(1);
    await expect(chevron(page, 2)).toHaveAttribute('aria-expanded', 'false');
    await page.keyboard.press('Escape');
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(2);
    await page.evaluate(surface.reload);
    await expect(chevron(page, 2)).toHaveAttribute('aria-expanded', 'true');
    await page.keyboard.press('Escape');
    await expect(panel(page)).toHaveCount(0);
    await expect(chevron(page, 2)).toBeFocused();
    await expect(chevron(page, 2)).toHaveAttribute('aria-expanded', 'false');
    // The keyboard opens it and leaves it by Tab, back to the chevron.
    await page.keyboard.press('Enter');
    await expect(region(page)).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    await expect(panel(page)).toHaveCount(0);
    await expect(chevron(page, 2)).toBeFocused();
    expect(await underneath(page)).toEqual(before);
    // A press elsewhere ends it.
    await page.keyboard.press('Enter');
    await expect(items(page)).toHaveCount(2);
    await page.mouse.click(700, 60);                           // the page header's empty middle
    await expect(panel(page)).toHaveCount(0);

    // The rest of the row still opens Details; a transfer that goes takes its list along.
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(2);
    state.rows = state.rows.filter(item => item.id !== 2);
    await page.evaluate(surface.reload);
    await expect(panel(page)).toHaveCount(0);
    await page.locator(`#${surface.body} tr[data-torrent-id="1"] .t-name`).click();
    await expect.poll(() => state.details).toBeGreaterThan(0);
    expect(errors).toEqual([]);
  });

  test(`${surface.name}: 2,000 files stay bounded, and the last one is reached`, async ({page}) => {
    await page.setViewportSize({width: 1280, height: 1400});
    const {state, errors} = await open(page, surface, [row(1, 2000), row(2, 3)]);
    const before = await underneath(page);
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(3);
    expect(await underneath(page)).toEqual(before);            // three files or two thousand: the table is the same
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);
    expect(await underneath(page)).toEqual(before);
    state.reads.length = 0;
    await region(page).focus();
    await page.keyboard.press('End');
    const last = items(page).filter({hasText: 'file-1-1999.bin'});
    await expect(last).toBeInViewport();
    await expect(last).toHaveAttribute('aria-posinset', '2000');
    expect(await underneath(page)).toEqual(before);
    await region(page).evaluate(node => { node.scrollTop = 1000 * node.querySelector('li').offsetHeight; });
    await expect(items(page).filter({hasText: 'file-1-1002.bin'})).toBeInViewport();
    expect(await items(page).count()).toBeLessThanOrEqual(60);
    expect(state.reads.every(read => read.limit <= 100)).toBe(true);
    expect(state.most).toBe(1);                                // one read at a time
    expect(state.reads.length).toBeLessThanOrEqual(8);

    // However many live changes: at most one read every two seconds, of the page shown.
    const burst = () => page.evaluate(() => {
      for (let index = 0; index < 50; index += 1) document.dispatchEvent(new CustomEvent('downloadpulse:execution-activity-changed'));
    });
    const settled = state.reads.length;
    await burst();
    await expect.poll(() => state.reads.length, {timeout: 6000}).toBe(settled + 1);
    await burst();
    await expect.poll(() => state.reads.length, {timeout: 6000}).toBe(settled + 2);
    const [first, second] = state.reads.slice(-2);
    expect(second.at - first.at).toBeGreaterThanOrEqual(1900);
    expect(second.offset).toBe(first.offset);
    await expect(items(page).filter({hasText: 'file-1-1002.bin'})).toBeInViewport();      // nothing jumped

    // An answer for a list closed meanwhile draws nothing in the next one.
    await chevron(page, 1).click();
    state.delay = 400;
    await chevron(page, 2).click();
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);
    await page.waitForTimeout(500);                            // the first answer has come by now
    await expect(items(page).first()).toContainText('file-1-0.bin');
    state.delay = 0;
    // Closed: live changes ask for nothing.
    await chevron(page, 1).click();
    const closed = state.reads.length;
    await burst();
    await page.waitForTimeout(2200);                           // longer than the refresh interval
    expect(state.reads.length).toBe(closed);
    // A failure is said in the list, not hidden.
    state.fail = 500;
    await chevron(page, 2).click();
    await expect(region(page)).toContainText('Failed to load details');
    expect(errors).toEqual([]);
  });

  test(`${surface.name}: a list left, replaced, refused or handed to another session reads and draws nothing`, async ({page}) => {
    await page.setViewportSize({width: 1280, height: 800});
    const {state, errors} = await open(page, surface, [row(1, 2000), row(2, 3)]);
    const burst = () => page.evaluate(() =>
      document.dispatchEvent(new CustomEvent('downloadpulse:execution-activity-changed')));
    const go = view => page.evaluate(name => nav(document.querySelector(`#sidebar .nav-item[data-view="${name}"]`)), view);
    const session = id => page.evaluate(account => {
      const auth = window.downloadPulseAuth;
      window.downloadPulseAuth = {...auth, session: () => ({account_id: account, role: 'user', account_generation: 1})};
      document.dispatchEvent(new CustomEvent('downloadpulse:session-changed'));
    }, id);
    await session('one');
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);

    // Left with a read on its way: its answer draws nothing, and changes meanwhile ask for nothing.
    state.delay = 800;
    state.first[1] = {filename: 'overtaken.bin'};
    const before = state.reads.length;
    const asked = page.waitForRequest(request => new URL(request.url()).pathname === '/api/torrents/1/files');
    await burst();
    await asked;
    await go('help');
    await expect(panel(page)).toHaveCount(0);                  // another page ends it
    await burst();
    await page.waitForTimeout(2300);                           // the answer, and the refresh interval, are over
    expect(state.reads.length).toBe(before + 1);
    await expect(panel(page)).toHaveCount(0);
    // Back: closed, and opened again it reads what is so now.
    state.delay = 0;
    state.first[1] = {filename: 'current.bin'};
    await go(surface.view);
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'false');
    await chevron(page, 1).click();
    await expect(items(page).first()).toContainText('current.bin');

    // Left within a scroll's own pause: no read for it.
    const settled = state.reads.length;
    await region(page).evaluate(async (node, name) => {
      node.scrollTop = 1000 * node.querySelector('li').offsetHeight;
      await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
      nav(document.querySelector(`#sidebar .nav-item[data-view="${name}"]`));
    }, 'help');
    await page.waitForTimeout(300);                            // twice the pause
    expect(state.reads.length).toBe(settled);
    await go(surface.view);
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);
    await region(page).evaluate(node => { node.scrollTop = 1000 * node.querySelector('li').offsetHeight; });
    await expect(items(page).filter({hasText: 'file-1-1002.bin'})).toBeInViewport();

    // A hidden window reads nothing until it is shown.
    const hide = hidden => page.evaluate(value => {
      Object.defineProperty(document, 'hidden', {configurable: true, get: () => value});
      document.dispatchEvent(new Event('visibilitychange'));
    }, hidden);
    await hide(true);
    const hidden = state.reads.length;
    await burst();
    await page.waitForTimeout(2300);
    expect(state.reads.length).toBe(hidden);
    await hide(false);
    await expect.poll(() => state.reads.length).toBe(hidden + 1);

    // Rows an owner puts back from their markup bring no second list.
    await page.evaluate(id => {
      const body = document.getElementById(id);
      body.innerHTML = body.innerHTML;
      document.dispatchEvent(new CustomEvent(id === 't-tbody' ? 'downloadpulse:downloads-rendered' : 'downloadpulse:dashboard-recent-rendered'));
    }, surface.body);
    await expect(panel(page)).toHaveCount(1);
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'true');
    await expect(items(page).filter({hasText: 'file-1-1002.bin'})).toBeInViewport();

    // Another session, a refusal, and an emptied table each end it.
    await session('two');
    await expect(panel(page)).toHaveCount(0);
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'false');
    state.fail = 403;
    await chevron(page, 2).click();
    await expect(panel(page)).toHaveCount(0);
    state.fail = 0;
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(3);
    state.rows = [];
    await page.evaluate(surface.reload);
    await expect(panel(page)).toHaveCount(0);
    const ended = state.reads.length;
    await burst();
    await page.waitForTimeout(2300);
    expect(state.reads.length).toBe(ended);
    expect(errors).toEqual([]);
  });

  test(`${surface.name}: it fits at 320 and 780 px and right to left, in the page's language`, async ({page}) => {
    await page.setViewportSize({width: 780, height: 900});
    const {state} = await open(page, surface, [row(1, 20, {display_name: 'A long transfer title that has to give way first'})]);
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(20);
    const fits = async () => {
      const facts = await page.evaluate(id => {
        const at = node => node.getBoundingClientRect(), body = document.getElementById(id);
        const row = body.querySelector('tr[data-torrent-id]'), menu = at(document.querySelector('.dp-files-menu')), box = at(document.querySelector('.dp-files'));
        const toggle = at(row.querySelector('.dp-files-toggle')), name = at(row.querySelector('.t-name')), cell = at(row.cells[0]);
        const parts = [...document.querySelector('.dp-files-list li:nth-child(2)').children].map(at);
        const names = [...document.querySelectorAll('.dp-files-name')].map(node => at(node).width);
        const inside = (a, b) => a.left >= b.left - 1 && a.right <= b.right + 1;
        return {page: document.documentElement.scrollWidth - innerWidth, box: inside(menu, {left: 0, right: innerWidth}) && inside(box, menu) && menu.top >= 0 && menu.bottom <= innerHeight,
          parts: parts.every(part => inside(part, box) && part.width > 0), names: Math.min(...names) >= 90, toggle: inside(toggle, cell),
          after: getComputedStyle(row).direction === 'rtl' ? toggle.right <= name.left + 1 : toggle.left >= name.right - 1,
          overlap: parts.some((part, index) => parts.slice(index + 1).some(other =>
            part.left < other.right - 1 && other.left < part.right - 1))};
      }, surface.body);
      expect(facts).toEqual({page: expect.any(Number), box: true, parts: true, names: true, toggle: true, after: true, overlap: false});
      expect(facts.page).toBeLessThanOrEqual(0);
    };
    await fits();
    const reads = state.reads.length;
    await showLocale(page, 'ar');
    await expect(items(page)).toHaveCount(20);
    const named = await chevron(page, 1).getAttribute('aria-label');
    expect(named).not.toContain('Files');
    await expect(region(page)).toHaveAccessibleName(named);
    await fits();
    await shot(page, 'rtl-780');
    await page.setViewportSize({width: 320, height: 640});
    await page.evaluate(surface.reload);
    await expect(items(page)).toHaveCount(20);
    await fits();
    await shot(page, 'rtl-320');
    await showLocale(page, 'en');
    await fits();
    await shot(page, 'ltr-320');
    expect(state.reads.length).toBe(reads);                    // the same files in other words: nothing asked
  });

  test(`${surface.name}: it is as wide as its columns, whatever files are drawn, in the page's language`, async ({page}) => {
    await page.setViewportSize({width: 1440, height: 1000});
    const {state, errors} = await open(page, surface, [row(1, 2000)]);
    // The language's longest label is on one file far outside the first page.
    const longest = status => { state.far = {index: 1500, fields: {status, presentation_status: status,
      presentation_badge_status: status, presentation_error_category: null, presentation_retry_at: null, progress: 0}}; };
    const scroll = async index => {
      await region(page).evaluate((node, at) => { node.scrollTop = at * node.querySelector('li').offsetHeight; }, index);
      await expect(items(page).filter({hasText: `file-1-${index + 2}.bin`})).toBeInViewport();
    };
    // Read inside the browser's next frame: a resize is told to the page as that frame is made, before any
    // requestAnimationFrame callback and before it is painted. So nothing is judged before the page knows its size.
    const facts = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)).then(() => {
      const at = node => node.getBoundingClientRect(), item = document.querySelector('.dp-files-list li[aria-posinset="1501"]');
      const menu = at(document.querySelector('.dp-files-menu'));
      if (!item) return {width: menu.width};
      const [name, progress, status] = [...item.children].map(at), line = at(item), mark = at(item.querySelector('.badge'));
      const rtl = getComputedStyle(item).direction === 'rtl';
      return {width: menu.width, name: name.width, progress: progress.width, inside: menu.left >= 0 && menu.right <= innerWidth,
        whole: mark.left >= status.left - 1 && mark.right <= status.right + 1,
        before: rtl ? line.right - name.right : name.left - line.left, after: rtl ? mark.left - line.left : line.right - mark.right};
    }));
    const checked = async () => {
      const seen = await facts();
      expect(seen).toMatchObject({inside: true, whole: true});
      expect(Math.abs(seen.after - seen.before)).toBeLessThanOrEqual(1);  // as much room after the label as before the name
      return seen;
    };
    longest('waiting_for_slot');
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);
    const {width} = await facts();
    await shot(page, 'width-first-page');
    await scroll(1500);
    const english = await checked();
    expect(english.width).toBe(width);                         // drawing the longest label changed nothing
    expect(Math.abs(english.progress - 170)).toBeLessThanOrEqual(1);
    expect(Math.abs(english.name - 230)).toBeLessThanOrEqual(16);  // a scrollbar's own width is the name's to give
    await shot(page, 'width-longest');
    await scroll(0);
    expect((await facts()).width).toBe(width);

    // A longer language, narrower windows, and right to left.
    await scroll(1500);
    await showLocale(page, 'fr');
    const french = await checked();
    expect(french.width).toBeGreaterThan(width);
    await shot(page, 'width-fr');
    for (const narrower of [780, 600]) {
      await page.setViewportSize({width: narrower, height: 1000});
      expect((await checked()).name).toBeGreaterThanOrEqual(90);
    }
    await shot(page, 'width-fr-600');
    // Through a phone's layout and back: the same width again.
    await page.setViewportSize({width: 480, height: 1000});
    expect((await facts()).width).toBe(464);
    await page.setViewportSize({width: 1440, height: 1000});
    expect((await checked()).width).toBe(french.width);
    longest('waiting_for_executor');
    await showLocale(page, 'ar');
    await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:execution-activity-changed')));
    await expect(items(page).filter({has: page.locator('[data-dp-status="waiting_for_executor"]')})).toHaveCount(1, {timeout: 6000});
    await checked();
    await shot(page, 'width-ar');
    expect(errors).toEqual([]);
  });

  test(`${surface.name}: a file's status explains itself above the list, as in Details, and does nothing to the row`, async ({page}) => {
    await page.setViewportSize({width: 1440, height: 900});
    const {state, errors} = await open(page, surface, [row(1, 6)]);
    state.first[1] = {status: 'error', presentation_status: 'requires_attention', presentation_label: 'Requires attention',
      presentation_badge_status: 'error', quiescence_reason: 'recovery_exhausted', progress: 12};
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(6);
    const tip = page.locator('#dp-tooltip'), mark = items(page).first().locator('.badge');
    await mark.hover();
    await expect(tip).toBeVisible();
    await expect(tip).toHaveText(SAYS.exhausted);
    // Drawn over the panel: what is at the tooltip's own middle is the tooltip.
    expect(await tip.evaluate(node => { const box = node.getBoundingClientRect(); node.style.pointerEvents = 'auto';
      return node.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)); })).toBe(true);
    await shot(page, 'badge-explained');
    await page.mouse.move(2, 2);
    await expect(tip).toBeHidden();
    // The keyboard reaches it; the first Escape is the explanation's, the second the list's.
    await region(page).focus();
    await page.keyboard.press('Tab');
    await expect(mark).toBeFocused();
    await expect(tip).toHaveText(SAYS.exhausted);
    await page.evaluate(() => document.dispatchEvent(new CustomEvent('downloadpulse:execution-activity-changed')));
    const reads = state.reads.length;
    state.first[1] = {...state.first[1], progress: 13};
    await expect.poll(() => state.reads.length, {timeout: 6000}).toBe(reads + 1);
    await expect(items(page).first()).toContainText('13%');
    await expect(mark).toBeFocused();                          // drawn again, it keeps the keyboard
    await page.keyboard.press('Escape');
    await expect(tip).toBeHidden();
    await expect(panel(page)).toHaveCount(1);
    await page.keyboard.press('Escape');
    await expect(panel(page)).toHaveCount(0);
    // A finished file says so on hover and is no stop for the keyboard.
    state.first[1] = {};
    await chevron(page, 1).click();
    await expect(items(page).first().locator('.badge')).toHaveAttribute('data-dp-status', 'completed');
    await expect(items(page).first().locator('.badge')).not.toHaveAttribute('tabindex', /.*/);
    await items(page).first().locator('.badge').hover();
    await expect(tip).toHaveText(SAYS.completed);
    await items(page).first().locator('.badge').click();
    expect(state.details).toBe(0);
    expect(errors).toEqual([]);
  });

  test(`${surface.name}: near the window's end it opens above, and it goes with a chevron scrolled out of the table`, async ({page}) => {
    await page.setViewportSize({width: 1280, height: 800});
    const {errors} = await open(page, surface, Array.from({length: 40}, (_, index) => row(index + 1, 20)));
    // The last chevron the table shows whole, and one far enough down that both sides are possible.
    const lowest = await page.evaluate(id => {
      const frame = document.getElementById(id).closest('table').parentElement.getBoundingClientRect();
      const seen = [...document.querySelectorAll(`#${id} .dp-files-toggle`)].filter(node =>
        node.getBoundingClientRect().bottom < Math.min(frame.bottom, innerHeight) - 4);
      return seen.at(-1).closest('tr').dataset.torrentId;
    }, surface.body);
    const before = await underneath(page);
    await chevron(page, lowest).click();
    await expect(items(page)).toHaveCount(20);
    expect(await placed(page, lowest)).toEqual({inside: true, side: 'above'});
    expect(await underneath(page)).toEqual(before);
    await shot(page, 'above');
    // The window resized: still beside its name, whole in the window.
    await page.setViewportSize({width: 1000, height: 780});
    const after = await placed(page, lowest);
    if (after) expect(after.inside).toBe(true);
    await page.keyboard.press('Escape');
    // The table scrolled: the list follows its name, and ends once that is out of sight.
    await page.setViewportSize({width: 1280, height: 420});
    await page.evaluate(surface.reload);
    await chevron(page, 1).scrollIntoViewIfNeeded();
    await chevron(page, 1).click();
    await expect(panel(page)).toHaveCount(1);
    const away = await page.evaluate(id => {
      let node = document.getElementById(id).closest('table');
      while (node && !(node.scrollHeight > node.clientHeight + 200 && /auto|scroll/.test(getComputedStyle(node).overflowY))) node = node.parentElement;
      (node || document.scrollingElement).scrollTop += 2000;
      return (node || document.scrollingElement).scrollTop;
    }, surface.body);
    expect(away).toBeGreaterThan(100);
    await expect(panel(page)).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}
