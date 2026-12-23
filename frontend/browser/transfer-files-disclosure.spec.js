// A transfer's files in place (ui-transfer-files.js): the chevron after a
// multi-file transfer's name and the read-only list it opens beneath the row.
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

async function open(page, surface, rows) {
  const state = {rows, reads: [], details: 0, delay: 0, fail: false, first: {}, live: 0, most: 0};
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
  const panel = page => page.locator(`#${surface.body} .dp-files-row`);
  const region = page => panel(page).locator('.dp-files');
  const items = page => panel(page).locator('li');
  const shot = async (page, name) => {
    if (process.env.DP_EVIDENCE_DIR) await page.screenshot({path: `${process.env.DP_EVIDENCE_DIR}/${surface.body}-${name}.png`});
  };

  test(`${surface.name}: a multi-file transfer opens its files in place, read-only, one at a time`, async ({page}) => {
    await page.setViewportSize({width: 1440, height: 900});
    // Three links to one file are one file.
    const {state, errors} = await open(page, surface, [row(1, 20), row(4, 1), row(3, 1, {link_count: 3}), row(2, 2)]);
    await expect(chevron(page, 1)).toHaveAccessibleName('Files (20)');
    await expect(chevron(page, 3)).toHaveCount(0);
    const heights = () => page.locator(`#${surface.body} tr[data-torrent-id]`).evaluateAll(all =>
      all.map(item => Math.round(item.getBoundingClientRect().height)));
    const before = await heights();
    expect(before[0]).toBe(before[1]);                         // the chevron makes no row taller
    expect(state.reads).toEqual([]);                           // closed, nothing is asked

    await chevron(page, 1).click();
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'true');
    await expect(region(page)).toHaveAccessibleName('Files (20)');
    await expect(items(page)).toHaveCount(20);
    expect(await chevron(page, 1).getAttribute('aria-controls')).toBe(await region(page).getAttribute('id'));
    // Beneath its own row; no transfer of its own, nothing to press in it, Details not opened.
    expect(await panel(page).evaluate(node => node.previousElementSibling.dataset.torrentId)).toBe('1');
    expect(await panel(page).getAttribute('data-torrent-id')).toBeNull();
    await expect(panel(page).locator('button,a,input,select')).toHaveCount(0);
    await items(page).first().click();
    expect(state.details).toBe(0);
    expect(await heights()).toEqual(before);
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

    // Another one closes it; the keyboard closes that, and focus stays on the chevron.
    await chevron(page, 2).focus();
    await page.keyboard.press('Enter');
    await expect(items(page)).toHaveCount(2);
    await expect(panel(page)).toHaveCount(1);
    await expect(chevron(page, 1)).toHaveAttribute('aria-expanded', 'false');
    await page.evaluate(surface.reload);
    await expect(chevron(page, 2)).toBeFocused();
    await page.keyboard.press('Space');
    await expect(panel(page)).toHaveCount(0);
    await expect(chevron(page, 2)).toBeFocused();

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
    await page.setViewportSize({width: 1280, height: 800});
    const {state, errors} = await open(page, surface, [row(1, 2000), row(2, 3)]);
    await chevron(page, 1).click();
    await expect(items(page)).toHaveCount(60);
    await region(page).focus();
    await page.keyboard.press('End');
    const last = items(page).filter({hasText: 'file-1-1999.bin'});
    await expect(last).toBeInViewport();
    await expect(last).toHaveAttribute('aria-posinset', '2000');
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
    await chevron(page, 1).click();
    await chevron(page, 2).click();
    await expect(items(page)).toHaveCount(3);
    await page.waitForTimeout(500);                            // the first answer has come by now
    await expect(items(page).first()).toContainText('file-2-0.bin');
    state.delay = 0;
    // Closed: live changes ask for nothing.
    await chevron(page, 2).click();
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
    await burst();
    await page.waitForTimeout(2300);                           // the answer, and the refresh interval, are over
    expect(state.reads.length).toBe(before + 1);
    await expect(items(page).first()).not.toContainText('overtaken.bin');
    // Back: what it missed, once.
    state.delay = 0;
    state.first[1] = {filename: 'current.bin'};
    await go(surface.view);
    await expect(items(page).first()).toContainText('current.bin');

    // Left within a scroll's own pause: no read for it; back, it stands there and reads that page.
    const settled = state.reads.length;
    await region(page).evaluate(async (node, name) => {
      node.scrollTop = 1000 * node.querySelector('li').offsetHeight;
      await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
      nav(document.querySelector(`#sidebar .nav-item[data-view="${name}"]`));
    }, 'help');
    await page.waitForTimeout(300);                            // twice the pause
    expect(state.reads.length).toBe(settled);
    await go(surface.view);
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
      const body = document.getElementById(id), keep = window.DPTransferFiles.hold(body);
      body.innerHTML = body.innerHTML;
      keep();
    }, surface.body);
    await expect(panel(page)).toHaveCount(1);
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
        const row = body.querySelector('tr[data-torrent-id]'), box = at(body.querySelector('.dp-files'));
        const toggle = at(row.querySelector('.dp-files-toggle')), name = at(row.querySelector('.t-name')), cell = at(row.cells[0]);
        const parts = [...body.querySelector('.dp-files-list li:nth-child(2)').children].map(at);
        const table = at(body.closest('table'));
        const inside = (a, b) => a.left >= b.left - 1 && a.right <= b.right + 1;
        return {page: document.documentElement.scrollWidth - innerWidth, box: inside(box, {left: 0, right: innerWidth}) && inside(box, table),
          parts: parts.every(part => inside(part, box) && part.width > 0), toggle: inside(toggle, cell),
          after: getComputedStyle(row).direction === 'rtl' ? toggle.right <= name.left + 1 : toggle.left >= name.right - 1,
          overlap: parts.some((part, index) => parts.slice(index + 1).some(other =>
            part.left < other.right - 1 && other.left < part.right - 1))};
      }, surface.body);
      expect(facts).toEqual({page: expect.any(Number), box: true, parts: true, toggle: true, after: true, overlap: false});
      expect(facts.page).toBeLessThanOrEqual(0);
    };
    await fits();
    const reads = state.reads.length;
    await showLocale(page, 'ar');
    await expect(items(page)).toHaveCount(20);
    expect(await chevron(page, 1).getAttribute('aria-label')).toBe(await region(page).getAttribute('aria-label'));
    expect(await region(page).getAttribute('aria-label')).not.toContain('Files');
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
}
