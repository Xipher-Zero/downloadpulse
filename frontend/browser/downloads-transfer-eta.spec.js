const { test, expect } = require('@playwright/test');

// DP 1.0.14: a downloading transfer's estimated time remaining, beneath its
// primary bar in Downloads. The browser renders the backend's one estimate
// (``acquisition_eta``) -- H:MM:SS or M:SS, alike held or not, "ETA ∞" while it acquires
// without a number, or "—" -- and never counts it down
// on its own. Mocked rows: no backend state is read or written.

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
}

function observeRuntime(page) {
  const errors = [];
  page.on('pageerror', error => errors.push(`pageerror: ${error.message}`));
  page.on('console', message => { if (message.type() === 'error') errors.push(`console: ${message.text()}`); });
  return errors;
}

function item(id, eta, {status = 'downloading', progress = 40} = {}) {
  return {
    id, name: `Estimate ${id}`, status, presentation_status: status,
    presentation_label: status, presentation_badge_status: status, attention_required: false,
    progress, active_execution_progress: null, active_execution_basis: null, size_bytes: 1000, source: 'manual',
    hash: '', label: '', created_at: '2026-10-23T00:00:00Z', current_source_identity: {kind: 'link'},
    providers: [], historical_providers: [], delivering_provider_ids: [], input_required: null,
    acquisition_eta: eta,
  };
}

let served = [];

async function downloads(page, items) {
  served = items;
  await page.route(url => url.pathname === '/api/torrents', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({items: served, total: served.length}),
  }));
  await page.goto('/');
  await page.evaluate(async () => {
    nav(document.querySelector('#sidebar .nav-item[data-view="torrents"]'));
    await loadTorrents();
  });
}

// A width change can move the shell between the drawer, the compact rail and
// the full sidebar, and the sidebar animates its width: geometry is read once
// that transition has finished (the real CSS transition, not a sleep).
async function resize(page, width) {
  await page.setViewportSize({width, height: 900});
  await page.waitForFunction(() =>
    document.getElementById('sidebar').getAnimations().every(animation => animation.playState !== 'running'));
}

function cell(page, id) {
  return page.locator(`#t-tbody tr[data-torrent-id="${id}"] [data-role="transfer-progress"]`);
}

test('the estimate renders compactly, held, infinite, or unavailable, and only while downloading', async ({ page }) => {
  await isolateExternalFonts(page);
  const errors = observeRuntime(page);
  await downloads(page, [
    item(9801, {seconds: 3725, held: false}),
    item(9802, {seconds: 3725, held: true}),
    item(9803, null),
    item(9804, {seconds: 100 * 3600 + 65, held: false}),          // 100 h never wraps at 24
    item(9805, {seconds: 9999 * 3600 + 59 * 60 + 59, held: false}), // the ceiling
    item(9806, {seconds: 9999 * 3600 + 59 * 60 + 60, held: false}), // past it
    item(9807, {seconds: -5, held: false}),
    item(9808, {seconds: 12.5, held: false}),
    item(9809, {seconds: 30, held: false}, {status: 'queued'}),
    item(9810, {seconds: 30, held: false}, {status: 'paused'}),
    item(9811, {seconds: 3725, held: false, estimated: true}),
    item(9812, {seconds: 30, held: false}),
    item(9813, {seconds: 210, held: false}),
    item(9814, {seconds: 1830, held: false}),
    item(9815, {seconds: 3599, held: false}),
    item(9816, {seconds: 3600, held: false}),
    item(9817, {seconds: 123 * 3600 + 30 * 60 + 30, held: false}),
    item(9818, {seconds: null, held: false, estimated: false, indeterminate: true}),
    item(9819, {seconds: null, held: false, estimated: true, indeterminate: true}),
    item(9820, {seconds: null, held: false, estimated: false, indeterminate: true}, {status: 'queued'}),
  ]);
  const eta = id => cell(page, id).locator('[data-role="transfer-eta"]');
  await expect(eta(9801)).toHaveText('ETA 1:02:05');
  await expect(eta(9801)).toHaveAttribute('aria-label', 'Estimated time remaining 1:02:05');
  // Held or best-effort, a figure reads and looks exactly like any other:
  // the same class, words, tooltip and type.
  const neutral = await page.evaluate(ids => ids.map(id => {
    const element = document.querySelector(`#t-tbody tr[data-torrent-id="${id}"] [data-role="transfer-eta"]`);
    const style = getComputedStyle(element);
    return [element.className, element.getAttribute('aria-label'), element.getAttribute('data-tooltip'),
            style.fontStyle, style.fontWeight, style.fontFamily, style.fontSize, style.color];
  }), [9801, 9802, 9811]);
  expect(neutral[1]).toEqual(neutral[0]);
  expect(neutral[2]).toEqual(neutral[0]);
  expect(neutral[0][0]).toBe('prog-eta');
  expect(neutral[0][3]).toBe('normal');
  expect(neutral[0][2]).toBe('Estimated time remaining for the download, a prediction; processing afterwards is not included');
  await expect(eta(9802)).toHaveText('ETA 1:02:05');
  await expect(eta(9803)).toHaveText('—');
  await expect(eta(9804)).toHaveText('ETA 100:01:05');
  await expect(eta(9805)).toHaveText('ETA 9999:59:59');
  for (const id of [9806, 9807, 9808]) await expect(eta(id)).toHaveText('—');
  for (const id of [9809, 9810, 9820]) await expect(eta(id)).toHaveCount(0);   // not downloading: none, not even ∞
  await expect(eta(9811)).toHaveText('ETA 1:02:05');
  // Compact: M:SS under an hour, H:MM:SS from one, hours never wrapping.
  const compact = {9812: 'ETA 0:30', 9813: 'ETA 3:30', 9814: 'ETA 30:30', 9815: 'ETA 59:59', 9816: 'ETA 1:00:00',
                   9817: 'ETA 123:30:30'};
  for (const [id, text] of Object.entries(compact)) await expect(eta(Number(id))).toHaveText(text);
  // Acquiring without a number: infinity, never a figure, and said so.
  for (const id of [9818, 9819]) {
    await expect(eta(id)).toHaveText('ETA ∞');
    await expect(eta(id)).toHaveClass(/is-indeterminate/);
    await expect(eta(id)).toHaveAttribute('aria-label', 'Estimated time remaining: cannot be estimated while downloading');
  }
  expect(await page.locator('#t-tbody [data-role="transfer-eta"]').allInnerTexts()).not.toContainEqual(
    expect.stringContaining('~'));
  // The primary percentage label is unchanged beside it.
  await expect(cell(page, 9801).locator('.prog-pct')).toHaveText('40%');
  expect(errors).toEqual([]);
});

test('the estimate sits right-aligned beneath the bar without moving the row', async ({ page }) => {
  await isolateExternalFonts(page);
  await downloads(page, [item(9821, {seconds: 9999 * 3600 + 59 * 60 + 59, held: false})]);
  const measure = () => page.evaluate(() => {
    const cell = document.querySelector('#t-tbody tr[data-torrent-id="9821"] [data-role="transfer-progress"]');
    const box = element => { const r = element.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top, bottom: r.bottom}; };
    const eta = cell.querySelector('[data-role="transfer-eta"]');
    const result = {bar: box(cell.querySelector('.prog')), pct: box(cell.querySelector('.prog-pct')),
                    eta: eta && box(eta), cellHeight: cell.getBoundingClientRect().height,
                    overflow: cell.scrollWidth > cell.clientWidth,
                    whiteSpace: eta && getComputedStyle(eta).whiteSpace,
                    numeric: eta && getComputedStyle(eta).fontVariantNumeric};
    return result;
  });
  // Every Downloads layout that shows the progress column (hidden at 901-1050 px and at 779 px and below).
  for (const width of [1440, 1100, 900, 780]) {
    await resize(page, width);
    const withEta = await measure();
    expect(Math.abs(withEta.eta.right - withEta.bar.right)).toBeLessThanOrEqual(1.5);   // right-aligned to the bar
    expect(withEta.eta.top).toBeGreaterThanOrEqual(withEta.bar.bottom - 0.5);          // beneath it
    expect(withEta.eta.top, `width ${width}`).toBeLessThan(withEta.pct.bottom);       // on the label's line
    // The block label spans the line, so overlap is judged on its text.
    const textOverlap = await page.evaluate(() => {
      const cell = document.querySelector('#t-tbody tr[data-torrent-id="9821"] [data-role="transfer-progress"]');
      const range = document.createRange();
      range.selectNodeContents(cell.querySelector('.prog-pct'));
      const text = range.getBoundingClientRect(), eta = cell.querySelector('[data-role="transfer-eta"]').getBoundingClientRect();
      return !(eta.left >= text.right || eta.right <= text.left || eta.top >= text.bottom || eta.bottom <= text.top);
    });
    expect(textOverlap, `width ${width}`).toBe(false);
    expect(withEta.overflow, `width ${width}`).toBe(false);
    expect(withEta.whiteSpace).toBe('nowrap');
    expect(withEta.numeric).toContain('tabular-nums');
    // A changing value never moves the row: "—", "ETA ∞" and every estimate
    // under a day take the reserved width.
    const heights = await page.evaluate(values => {
      const cell = document.querySelector('#t-tbody tr[data-torrent-id="9821"] [data-role="transfer-progress"]');
      const html = cell.innerHTML;
      const height = eta => { cell.innerHTML = progress(40, 'downloading', null, null, eta); return cell.getBoundingClientRect().height; };
      const result = {without: (cell.innerHTML = progress(40, 'downloading', null, null), cell.getBoundingClientRect().height),
                      values: values.map(height)};
      cell.innerHTML = html;
      return result;
    }, [null, {seconds: 5, held: false}, {seconds: null, held: false, indeterminate: true},
        {seconds: 23 * 3600 + 59 * 60 + 59, held: true, estimated: true}]);
    expect(new Set(heights.values).size, `width ${width}`).toBe(1);
    // Where the column has room, the row is exactly as tall as without an estimate.
    if (width === 1440) expect(Math.abs(heights.values[0] - heights.without)).toBeLessThanOrEqual(0.5);
  }
  // Where the layout hides the progress column (mobile), the estimate goes with its bar.
  for (const width of [779, 390]) {
    await resize(page, width);
    await expect(cell(page, 9821)).toBeHidden();
    await expect(cell(page, 9821).locator('[data-role="transfer-eta"]')).toBeHidden();
  }
});

test('a live progress update and a full refresh show the same estimate', async ({ page }) => {
  await isolateExternalFonts(page);
  await downloads(page, [item(9831, {seconds: 90, held: false})]);
  const eta = cell(page, 9831).locator('[data-role="transfer-eta"]');
  await expect(eta).toHaveText('ETA 1:30');
  const patch = update => page.evaluate(update => patchProgressOnlyTransferEvent(
    {progress_only: true, items: [{id: 9831, status: 'downloading', progress: 45, active_execution_progress: null,
                                   active_execution_basis: null, status_changed: false, ...update}]}), update);
  expect(await patch({acquisition_eta: {seconds: 85, held: false}})).toBe(true);
  await expect(eta).toHaveText('ETA 1:25');
  const live = await cell(page, 9831).innerHTML();
  served[0] = {...served[0], progress: 45, acquisition_eta: {seconds: 85, held: false}};
  await page.evaluate(() => loadTorrents());
  expect(await cell(page, 9831).innerHTML()).toBe(live);           // one renderer, one truth
  // Held and best-effort toggling while the bar moves leaves the estimate's
  // element exactly as it was: never replaced, never touched.
  await page.evaluate(() => {
    window.__eta = document.querySelector('#t-tbody tr[data-torrent-id="9831"] [data-role="transfer-eta"]');
    window.__etaMutations = 0;
    new MutationObserver(records => { window.__etaMutations += records.length; })
      .observe(window.__eta, {attributes: true, childList: true, characterData: true, subtree: true});
  });
  let progressValue = 45;
  for (const flags of [{held: true}, {held: false, estimated: true}, {held: true, estimated: true}, {held: false}]) {
    progressValue += 0.5;
    await patch({progress: progressValue, acquisition_eta: {seconds: 85, ...flags}});
    await expect(cell(page, 9831).locator('.prog-pct')).toHaveText(`${Math.round(progressValue)}%`);
  }
  expect(await page.evaluate(() => [
    window.__eta === document.querySelector('#t-tbody tr[data-torrent-id="9831"] [data-role="transfer-eta"]'),
    window.__etaMutations, window.__eta.className, window.__eta.getAttribute('aria-label'),
    getComputedStyle(window.__eta).fontStyle])).toEqual([true, 0, 'prog-eta', 'Estimated time remaining 1:25', 'normal']);
  // Hovered, its tooltip stays open through live updates that leave the
  // estimate as it reads, even though the open tooltip marks its host.
  await eta.hover();
  const tip = page.locator('#dp-tooltip');
  await expect(tip).toBeVisible();
  await expect(eta).toHaveAttribute('aria-describedby', 'dp-tooltip');
  for (const flags of [{held: true}, {held: false, estimated: true}, {held: false}]) {
    progressValue += 0.5;
    await patch({progress: progressValue, acquisition_eta: {seconds: 85, ...flags}});
    await expect(cell(page, 9831).locator('.prog-pct')).toHaveText(`${Math.round(progressValue)}%`);
  }
  expect(await page.evaluate(() =>
    window.__eta === document.querySelector('#t-tbody tr[data-torrent-id="9831"] [data-role="transfer-eta"]'))).toBe(true);
  await expect(tip).toBeVisible();
  await expect(tip).toHaveText('Estimated time remaining for the download, a prediction; processing afterwards is not included');
  await page.mouse.move(0, 0);
  await patch({progress: progressValue, acquisition_eta: {seconds: 82, held: false}});
  await expect(eta).toHaveText('ETA 1:22');                         // a new number is put up at once
  await patch({acquisition_eta: {seconds: null, held: false, estimated: false, indeterminate: true}});
  await expect(eta).toHaveText('ETA ∞');                            // acquiring, no number
  const infinite = await cell(page, 9831).innerHTML();
  served[0] = {...served[0], acquisition_eta: {seconds: null, held: false, estimated: false, indeterminate: true}};
  await page.evaluate(() => loadTorrents());
  expect(await cell(page, 9831).innerHTML()).toBe(infinite);       // the refresh agrees
  await patch({acquisition_eta: null});                             // past the hold: none
  await expect(eta).toHaveText('—');
  // Nothing counts it down between updates.
  await patch({acquisition_eta: {seconds: 60, held: false}});
  await page.waitForTimeout(2200);
  await expect(eta).toHaveText('ETA 1:00');
  // A status change is never patched: the authoritative refresh decides.
  expect(await patch({status_changed: true, status: 'paused'})).toBe(false);
});

test('the estimate stays legible in both themes', async ({ page }) => {
  await isolateExternalFonts(page);
  await downloads(page, [item(9841, {seconds: 754, held: false}), item(9842, {seconds: 754, held: true})]);
  const contrast = () => page.evaluate(() => {
    const parse = value => (value.match(/[\d.]+/g) || []).map(Number);
    const luminance = ([r, g, b]) => [r, g, b].map(channel => {
      const c = channel / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    }).reduce((sum, c, index) => sum + c * [0.2126, 0.7152, 0.0722][index], 0);
    const background = element => {
      for (let node = element; node; node = node.parentElement) {
        const [r, g, b, a = 1] = parse(getComputedStyle(node).backgroundColor);
        if (a >= 0.99) return [r, g, b];
      }
      return parse(getComputedStyle(document.body).backgroundColor);
    };
    return [...document.querySelectorAll('#t-tbody [data-role="transfer-eta"]')].map(element => {
      const fg = luminance(parse(getComputedStyle(element).color)), bg = luminance(background(element));
      return (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05);
    });
  });
  for (const theme of ['dark', 'light']) {
    if (theme === 'light') await page.evaluate(() => { document.body.classList.add('light'); });
    const ratios = await contrast();
    expect(ratios, theme).toHaveLength(2);                          // the measured and the held estimate
    for (const ratio of ratios) expect(ratio, theme).toBeGreaterThanOrEqual(4.5);
  }
});

test('Download Activity and Downloads show the same estimate, on refresh and on live updates', async ({ page }) => {
  await isolateExternalFonts(page);
  const errors = observeRuntime(page);
  const usenet = {...item(9851, {seconds: 90, held: false}, {progress: 0}), active_execution_progress: 47.9,
                  active_execution_basis: 'bytes'};
  await downloads(page, [usenet, item(9852, {seconds: 4000, held: false, estimated: true}), item(9853, null),
                         item(9854, {seconds: 30, held: false}, {status: 'paused'}),
                         item(9855, {seconds: null, held: false, estimated: false, indeterminate: true})]);
  await page.evaluate(async () => { await loadRecent(); });
  const both = id => [cell(page, id), page.locator(`#dash-tbody tr[data-torrent-id="${id}"] [data-role="transfer-progress"]`)];
  const etaText = async id => Promise.all(both(id).map(surface => surface.locator('[data-role="transfer-eta"]').allInnerTexts()));
  const same = async (id, expected) => expect(await etaText(id), `transfer ${id}`).toEqual([expected, expected]);
  await same(9851, ['ETA 1:30']);
  await same(9852, ['ETA 1:06:40']);                                  // approximate: no glyph
  await same(9855, ['ETA ∞']);                                        // acquiring, no number
  await same(9853, ['—']);                                            // unavailable
  await same(9854, []);                                               // not downloading: none on either
  for (const surface of both(9851)) await expect(surface.locator('.prog-pct')).toHaveText('47.9% estimated progress');
  const patch = (id, update) => page.evaluate(([id, update]) => patchProgressOnlyTransferEvent(
    {progress_only: true, items: [{id, status: 'downloading', progress: 0, active_execution_progress: 48.2,
                                   active_execution_basis: 'bytes', status_changed: false, ...update}]}), [id, update]);
  // A live update reaches both surfaces alike: a new figure, held, then none.
  expect(await patch(9851, {acquisition_eta: {seconds: 85, held: false}})).toBe(true);
  await same(9851, ['ETA 1:25']);
  const looks = () => Promise.all(both(9851).map(surface => surface.locator('[data-role="transfer-eta"]').evaluate(element =>
    [element.className, element.getAttribute('aria-label'), element.getAttribute('data-tooltip'),
     getComputedStyle(element).fontStyle])));
  const measured = await looks();
  await patch(9851, {acquisition_eta: {seconds: 85, held: true, estimated: true}});
  await same(9851, ['ETA 1:25']);
  expect(await looks()).toEqual(measured);                            // held or rough: the same on both
  expect(measured[0]).toEqual(measured[1]);
  expect(measured[0][3]).toBe('normal');
  await patch(9851, {acquisition_eta: {seconds: null, held: false, estimated: false, indeterminate: true}});
  await same(9851, ['ETA ∞']);
  await patch(9851, {acquisition_eta: null});
  await same(9851, ['—']);
  // A full refresh of each surface presents exactly what the live update left.
  served[0] = {...served[0], active_execution_progress: 48.2, acquisition_eta: null};
  const live = await Promise.all(both(9851).map(surface => surface.innerHTML()));
  await page.evaluate(async () => { await loadTorrents(); await loadRecent(); });
  expect(await Promise.all(both(9851).map(surface => surface.innerHTML()))).toEqual(live);
  // A lifecycle change is never patched: both refresh, and the paused row has no estimate.
  expect(await patch(9851, {status: 'paused', status_changed: true})).toBe(false);
  served[0] = {...served[0], status: 'paused', presentation_status: 'paused', presentation_badge_status: 'paused',
               acquisition_eta: {seconds: 85, held: false}};
  await page.evaluate(async () => { await loadTorrents(); await loadRecent(); });
  await same(9851, []);
  expect(errors).toEqual([]);
});

test('the percentage and its ETA share one line beneath the bar at every width that shows Progress', async ({ page }) => {
  await isolateExternalFonts(page);
  // The reported Usenet row (nothing verified, 47.9% acquired by the service),
  // the widest line ("100.0%" and the widest estimate under 1000 h) and a
  // verified row with an in-flight lane.
  const usenet = {...item(9861, {seconds: 2318, held: false}, {progress: 0}), active_execution_progress: 47.9,
                  active_execution_basis: 'bytes'};
  const widest = {...item(9862, {seconds: 999 * 3600 + 59 * 60 + 59, held: false, estimated: true}, {progress: 0}),
                  active_execution_progress: 100, active_execution_basis: 'bytes'};
  const verified = {...item(9863, {seconds: 2318, held: true}, {progress: 41}), active_execution_progress: 76,
                    active_execution_basis: 'bytes'};
  await downloads(page, [usenet, widest, verified]);
  const geometry = id => page.evaluate(id => {
    const cell = document.querySelector(`#t-tbody tr[data-torrent-id="${id}"] [data-role="transfer-progress"]`);
    if (getComputedStyle(cell).display === 'none') return null;
    const pct = cell.querySelector('.prog-pct'), words = pct.querySelector('.prog-words');
    const range = document.createRange();
    range.selectNodeContents(pct);
    const text = [...range.getClientRects()].filter(rect => rect.width > 0);
    const eta = cell.querySelector('[data-role="transfer-eta"]').getBoundingClientRect();
    const bar = cell.querySelector('.prog').getBoundingClientRect();
    return {lines: new Set(text.map(rect => Math.round(rect.top))).size, sameLine: Math.abs(text[0].top - eta.top) <= 2,
            apart: Math.max(...text.map(rect => rect.right)) <= eta.left, aligned: Math.abs(eta.right - bar.right) <= 1.5,
            inside: eta.right <= bar.right + 1.5 && text[0].left >= bar.left - 1.5, overflow: cell.scrollWidth > cell.clientWidth + 1,
            words: words ? getComputedStyle(words).display !== 'none' : null, visible: pct.innerText.trim(),
            label: pct.getAttribute('aria-label')};
  }, id);
  // Downloads shows Progress at <=779 never, and from 780 at every width (1.0.14:
  // it is the column that flexes in the tablet table, never set aside).
  for (const width of [780, 800, 880, 881, 900, 1000, 1050, 1051, 1100, 1179, 1180, 1283, 1284, 1300, 1439, 1440, 1500,
                       1599, 1600, 1920, 2560]) {
    await resize(page, width);
    for (const id of [9861, 9862, 9863]) {
      const g = await geometry(id);
      expect(g, `width ${width}`).not.toBeNull();
      const where = `row ${id} at ${width}px`;
      expect(g.lines, where).toBe(1);                                   // one line, never two
      expect(g.sameLine && g.apart && g.aligned && g.inside, where).toBe(true);   // words left, ETA right, no overlap
      expect(g.overflow, where).toBe(false);                            // nothing cut or spilling
      expect(g.words, where).toBe(width >= 1600);                       // the words where they fit, else the figure
    }
    const usenetLine = await geometry(9861);
    expect(usenetLine.visible).toBe(width >= 1600 ? '47.9% estimated progress' : '47.9%');
    expect(usenetLine.label).toBe('47.9% estimated progress, not yet verified');   // the distinction stays announced
    expect((await geometry(9863)).label).toBe('41% verified');
  }
  for (const width of [390, 700, 779]) {
    await resize(page, width);
    expect(await geometry(9861), `width ${width}`).toBeNull();          // Progress steps aside on mobile, as before
  }
});

test('Download Activity keeps the percentage and its ETA on one line at every width', async ({ page }) => {
  await isolateExternalFonts(page);
  const usenet = {...item(9871, {seconds: 2318, held: false}, {progress: 0}), active_execution_progress: 47.9,
                  active_execution_basis: 'bytes'};
  const widest = {...item(9872, {seconds: 999 * 3600 + 59 * 60 + 59, held: false, estimated: true}, {progress: 0}),
                  active_execution_progress: 100, active_execution_basis: 'bytes'};
  const verified = {...item(9873, {seconds: 2318, held: true}, {progress: 41}), active_execution_progress: 76,
                    active_execution_basis: 'bytes'};
  await downloads(page, [usenet, widest, verified]);
  await page.evaluate(async () => { nav(document.querySelector('#sidebar .nav-item[data-view="dashboard"]')); await loadRecent(); });
  const geometry = id => page.evaluate(id => {
    const cell = document.querySelector(`#dash-tbody tr[data-torrent-id="${id}"] [data-role="transfer-progress"]`);
    const pct = cell.querySelector('.prog-pct'), words = pct.querySelector('.prog-words');
    const range = document.createRange();
    range.selectNodeContents(pct);
    const text = [...range.getClientRects()].filter(rect => rect.width > 0);
    const eta = cell.querySelector('[data-role="transfer-eta"]').getBoundingClientRect();
    const bar = cell.querySelector('.prog').getBoundingClientRect();
    return {lines: new Set(text.map(rect => Math.round(rect.top))).size, sameLine: Math.abs(text[0].top - eta.top) <= 2,
            apart: Math.max(...text.map(rect => rect.right)) <= eta.left, aligned: Math.abs(eta.right - bar.right) <= 1.5,
            overflow: cell.scrollWidth > cell.clientWidth + 1, words: getComputedStyle(words).display !== 'none',
            visible: pct.innerText.trim()};
  }, id);
  // The card clips what does not fit it: from 1200px nothing may. Below that
  // the Name column's 280px floor makes the tracks wider than the card and the
  // table scrolls sideways -- the Dashboard tablet's measured fit limit, left
  // visible until another column gives way.
  const clipped = () => page.evaluate(() => {
    const wrap = document.querySelector('#view-dashboard .dash-activity-table-wrap');
    const last = document.querySelector('#dash-tbody tr[data-torrent-id] td:last-child').getBoundingClientRect();
    return wrap.scrollWidth > wrap.clientWidth + 1 || last.right > wrap.getBoundingClientRect().right + 1;
  });
  // 1.0.14: below 780px Download Activity is its Transfer Summary, which shows
  // the primary value and track but no ETA (transfer-summary-mobile.spec.js);
  // its Progress column, and this line, are the desktop's.
  for (const width of [900, 1100, 1179, 1180, 1200, 1300, 1439, 1440, 1500, 1599, 1600, 1920, 2560]) {
    await resize(page, width);
    if (width >= 1200) expect(await clipped(), `width ${width}`).toBe(false);
    for (const id of [9871, 9872, 9873]) {
      const g = await geometry(id), where = `row ${id} at ${width}px`;
      expect(g.lines, where).toBe(1);
      expect(g.sameLine && g.apart && g.aligned, where).toBe(true);
      expect(g.overflow, where).toBe(false);
      expect(g.words, where).toBe(width >= 1600);
    }
    expect((await geometry(9871)).visible).toBe(width >= 1600 ? '47.9% estimated progress' : '47.9%');
  }
});

// ENH-01 (1.0.12 WS6): a downloading transfer's current download rate,
// immediately before its estimate (inline-start), from the backend's
// ``acquisition_bytes_per_second`` and written by the global speed's own
// formatter. Unknown is "—", never 0; where the line has no room for it whole
// it is set aside, never cut, and the estimate, row and actions do not move.
function rated(id, rate, eta = {seconds: 3725, held: false}, options = {}) {
  return {...item(id, eta, options), acquisition_bytes_per_second: rate};
}

test('the rate reads exactly as the global speed does, unknown as a dash, only while downloading', async ({ page }) => {
  await isolateExternalFonts(page);
  const errors = observeRuntime(page);
  // Expected text is written out from the formatter's rules (bytes/1024 per
  // unit, two decimals, the next unit from 100), not read back from it.
  const expected = {9901: [0, '0 KB/s'], 9902: [512, '<1 KB/s'], 9903: [1536, '1.50 KB/s'],
                    9904: [5452595, '5.20 MB/s'], 9905: [99 * 1024 * 1024, '99.00 MB/s'],
                    9906: [100 * 1024 * 1024, '0.10 GB/s']};
  await downloads(page, [...Object.entries(expected).map(([id, [bps]]) => rated(Number(id), bps)),
                         rated(9907, null), item(9908, {seconds: 30, held: false}),
                         rated(9909, 2048, {seconds: 30, held: false}, {status: 'paused'}),
                         rated(9910, 2048, null, {status: 'queued'})]);
  const rate = id => cell(page, id).locator('[data-role="transfer-rate"]');
  for (const [id, [bps, text]] of Object.entries(expected)) {
    await expect(rate(Number(id))).toHaveText(text);
    await expect(rate(Number(id))).toHaveAttribute('aria-label', `Download speed ${text}`);
    // The global indicator, given the same bytes/second, says the same.
    expect(await page.evaluate(bps => { updateRuntimeStatusBadge({liveBps: bps});
      return document.getElementById('runtime-badge-speed').textContent; }, bps), `${bps} B/s`).toBe(text);
  }
  await expect(rate(9904)).toHaveClass('prog-rate');
  await expect(rate(9904)).toHaveAttribute('data-tooltip', 'Current download speed of this download');
  for (const id of [9907, 9908]) {                                    // null or absent: unknown, not 0
    await expect(rate(id)).toHaveText('—');
    await expect(rate(id)).toHaveClass(/is-unavailable/);
    await expect(rate(id)).toHaveAttribute('aria-label', 'Download speed: not available');
  }
  for (const id of [9909, 9910]) await expect(rate(id)).toHaveCount(0);   // not downloading: none
  const style = await rate(9904).evaluate(element => { const s = getComputedStyle(element), e = getComputedStyle(
    element.closest('[data-role="transfer-progress"]').querySelector('[data-role="transfer-eta"]'));
  return [s.fontVariantNumeric, s.whiteSpace, s.fontFamily === e.fontFamily, s.fontSize === e.fontSize, s.color === e.color]; });
  expect(style).toEqual(['tabular-nums', 'nowrap', true, true, true]);
  expect(errors).toEqual([]);
});

test('the rate sits immediately before the estimate, mirrored in a right-to-left language, and follows live updates', async ({ page }) => {
  await isolateExternalFonts(page);
  await downloads(page, [rated(9921, 5452595)]);
  const placement = () => page.evaluate(() => {
    const cell = document.querySelector('#t-tbody tr[data-torrent-id="9921"] [data-role="transfer-progress"]');
    const box = element => element.getBoundingClientRect();
    const rate = box(cell.querySelector('[data-role="transfer-rate"]')), eta = box(cell.querySelector('[data-role="transfer-eta"]'));
    const bar = box(cell.querySelector('.prog'));
    const range = document.createRange();
    range.selectNodeContents(cell.querySelector('.prog-pct'));
    const pct = range.getBoundingClientRect();
    const rtl = getComputedStyle(cell).direction === 'rtl';
    // As 1.0.11 placed the estimate: at the bar's end, or, right to left,
    // beside the percentage (8px); the rate left of it in both.
    return {rtl, gap: Math.round(eta.left - rate.right),
            etaAtEnd: Math.abs(rtl ? eta.right - (pct.left - 8) : eta.right - bar.right) <= 1.5,
            sameTop: Math.abs(rate.top - eta.top) <= 0.5, clearOfPct: rtl ? rate.right <= pct.left : rate.left >= pct.right};
  });
  await resize(page, 1280);
  expect(await placement()).toEqual({rtl: false, gap: 8, etaAtEnd: true, sameTop: true, clearOfPct: true});
  await page.evaluate(() => window.DPI18n.setLocale('ar', {catalog: '/i18n/ar.js', dir: 'rtl'}));
  await page.evaluate(() => loadTorrents());
  await expect(cell(page, 9921).locator('[data-role="transfer-rate"]')).toHaveAttribute('aria-label', 'سرعة التنزيل 5.20 MB/s');
  expect(await placement()).toEqual({rtl: true, gap: 8, etaAtEnd: true, sameTop: true, clearOfPct: true});
  await page.evaluate(() => window.DPI18n.setLocale('en'));
  await page.evaluate(() => loadTorrents());
  // A live update carries the rate as the refresh does; one that reads the
  // same stays the very element it was.
  const rate = cell(page, 9921).locator('[data-role="transfer-rate"]');
  const patch = update => page.evaluate(update => patchProgressOnlyTransferEvent(
    {progress_only: true, items: [{id: 9921, status: 'downloading', progress: 40, active_execution_progress: null,
                                   active_execution_basis: null, status_changed: false,
                                   acquisition_eta: {seconds: 3725, held: false}, ...update}]}), update);
  expect(await patch({acquisition_bytes_per_second: 1536})).toBe(true);
  await expect(rate).toHaveText('1.50 KB/s');
  await page.evaluate(() => { window.__rate = document.querySelector('#t-tbody tr[data-torrent-id="9921"] [data-role="transfer-rate"]'); });
  await patch({progress: 41, acquisition_bytes_per_second: 1536});
  expect(await page.evaluate(() =>
    window.__rate === document.querySelector('#t-tbody tr[data-torrent-id="9921"] [data-role="transfer-rate"]'))).toBe(true);
  const live = await cell(page, 9921).innerHTML();
  served[0] = {...served[0], progress: 41, acquisition_bytes_per_second: 1536};
  await page.evaluate(() => loadTorrents());
  expect(await cell(page, 9921).innerHTML()).toBe(live);
  await patch({acquisition_bytes_per_second: null});
  await expect(rate).toHaveText('—');
  await patch({acquisition_bytes_per_second: 0});
  await expect(rate).toHaveText('0 KB/s');                           // a measured 0 is not unknown
});

test('the rate shows only where the line has room for it whole, and moves nothing', async ({ page }) => {
  await isolateExternalFonts(page);
  // The widest line (100.0% and the widest estimate under 1000 h), at the
  // widest rate; a failed row holding a pause gives Downloads three actions.
  const widest = {...rated(9931, 99 * 1024 * 1024, {seconds: 999 * 3600 + 59 * 60 + 59, held: false}, {progress: 0}),
                  active_execution_progress: 100, active_execution_basis: 'bytes'};
  const three = {...rated(9932, null, null), status: 'error', presentation_status: 'paused', presentation_badge_status: 'paused'};
  const measure = surface => page.evaluate(surface => {
    const cell = document.querySelector(`${surface} tr[data-torrent-id="9931"] [data-role="transfer-progress"]`);
    if (!cell || !cell.getClientRects().length) return null;
    const box = element => element.getBoundingClientRect();
    const slot = box(cell.querySelector('.prog-rate-slot')), rate = box(cell.querySelector('[data-role="transfer-rate"]'));
    const eta = box(cell.querySelector('[data-role="transfer-eta"]')), line = box(cell.querySelector('.prog-line'));
    const range = document.createRange();
    range.selectNodeContents(cell.querySelector('.prog-pct'));
    const pct = range.getBoundingClientRect();
    const shown = rate.top >= slot.top - 0.5 && rate.bottom <= slot.bottom + 0.5;
    const sameLine = Math.abs(eta.top - pct.top) <= 2;
    // Room beside the percentage for the rate's reserved width and its 8px.
    const room = (sameLine ? eta.left - pct.right - 8 : eta.left - line.left) - (rate.width + 8);
    return {shown, peek: !shown && rate.top < slot.bottom - 0.5, room, sameLine,
            overflow: cell.scrollWidth > cell.clientWidth + 1};
  }, surface);
  const show = (view, surface) => page.evaluate(async ([view, surface]) => {
    nav(document.querySelector(`#sidebar .nav-item[data-view="${view}"]`));
    if (view === 'dashboard') await loadRecent(); else await loadTorrents();
  }, [view, surface]);
  for (const rows of [[widest], [widest, three]]) {
    await downloads(page, rows);
    for (const [view, surface] of [['torrents', '#t-tbody'], ['dashboard', '#dash-tbody']]) {
      await show(view, surface);
      for (const width of [320, 390, 779, 780, 800, 881, 900, 987, 988, 1166, 1280, 1283, 1284, 1300, 1340, 1360, 1440,
                           1599, 1600, 1920]) {
        await resize(page, width);
        const where = `${surface} with ${rows.length} rows at ${width}px`;
        const g = await measure(surface);
        if (width < 780) {                                            // the handheld summary: no ETA, no rate
          expect(await page.locator(`${surface} [data-role="transfer-rate"]:visible`).count(), where).toBe(0);
          continue;
        }
        expect(g, where).not.toBeNull();
        expect(g.peek, where).toBe(false);                            // whole or not at all
        expect(g.overflow, where).toBe(false);
        if (g.room >= 1) expect(g.shown, where).toBe(true);           // room: shown
        if (g.room <= -1) expect(g.shown, where).toBe(false);         // none: set aside
      }
    }
    // Clear of every boundary: the compact Downloads table has room, the words
    // at 1600px leave none, and 1920px has room again.
    await show('torrents', '#t-tbody');
    for (const [width, shown] of [[1280, true], [1600, false], [1920, true]]) {
      await resize(page, width);
      expect((await measure('#t-tbody')).shown, `Downloads at ${width}px`).toBe(shown);
    }
  }
});


/* V6 (1.0.12 validation, corrected as V6b): the estimate stands exactly
 * where 1.0.11 (724943e) put it -- in a left-to-right language its text ends
 * at the bar's end; in a right-to-left one it sits right, 8px from the
 * percentage -- and only the rate moved: a fixed 8px left of the estimate's
 * slot, reserved for "ETA 23:59:59" in the shown language, so an estimate of
 * any length within that never moves it. The expected positions are the
 * estimate's text as measured on 724943e for this one fixture (one row, an
 * existing install, 900px tall), on Downloads and Download Activity, at 1280
 * and 780px; the handheld summary (below 780px) shows neither, as in 1.0.11. */
const V6_ETAS = {'0:05': {seconds: 5}, '12:34': {seconds: 754}, '12:34:56': {seconds: 12 * 3600 + 34 * 60 + 56},
  '23:59:59': {seconds: 23 * 3600 + 59 * 60 + 59}, '30:00:00': {seconds: 30 * 3600}, '999:59:59': {seconds: 999 * 3600 + 59 * 60 + 59},
  'inf': {seconds: null, indeterminate: true}, 'none': null};
const V6_WITHIN_RESERVE = ['0:05', '12:34', '12:34:56', '23:59:59', 'inf', 'none'];
// [left, right] of the estimate's text on 724943e (G9-R V6b measurement).
const V6_ETA_724943E = {
  torrents: {
    1280: {en: {'0:05': [964, 1012], '12:34': [958, 1012], '12:34:56': [940, 1012], '23:59:59': [940, 1012], '30:00:00': [940, 1012], '999:59:59': [934, 1012], inf: [982, 1012], none: [1006, 1012]},
           ar: {'0:05': [742, 802], '12:34': [736, 802], '12:34:56': [718, 802], '23:59:59': [718, 802], '30:00:00': [718, 802], '999:59:59': [712, 802], inf: [760, 802], none: [796, 802]}},
    780: {en: {'0:05': [548, 596], '12:34': [542, 596], '12:34:56': [524, 596], '23:59:59': [524, 596], '30:00:00': [524, 596], '999:59:59': [518, 596], inf: [566, 596], none: [590, 596]},
          ar: {'0:05': [242, 302], '12:34': [236, 302], '12:34:56': [218, 302], '23:59:59': [218, 302], '30:00:00': [218, 302], '999:59:59': [212, 302], inf: [260, 302], none: [296, 302]}}},
  dashboard: {
    1280: {en: {'0:05': [800.94, 848.94], '12:34': [794.94, 848.94], '12:34:56': [776.94, 848.94], '23:59:59': [776.94, 848.94], '30:00:00': [776.94, 848.94], '999:59:59': [770.94, 848.94], inf: [818.94, 848.94], none: [842.94, 848.94]},
           ar: {'0:05': [557.5, 617.5], '12:34': [551.5, 617.5], '12:34:56': [533.5, 617.5], '23:59:59': [533.5, 617.5], '30:00:00': [533.5, 617.5], '999:59:59': [527.5, 617.5], inf: [575.5, 617.5], none: [611.5, 617.5]}},
    780: {en: {'0:05': [614, 662], '12:34': [608, 662], '12:34:56': [590, 662], '23:59:59': [590, 662], '30:00:00': [590, 662], '999:59:59': [584, 662], inf: [632, 662], none: [656, 662]},
          ar: {'0:05': [242, 302], '12:34': [236, 302], '12:34:56': [218, 302], '23:59:59': [218, 302], '30:00:00': [218, 302], '999:59:59': [212, 302], inf: [260, 302], none: [296, 302]}}},
};

test('the estimate stands where 1.0.11 put it and the rate holds one place left of it, in both directions', async ({ page }) => {
  test.setTimeout(90000);
  await isolateExternalFonts(page);
  await page.route(url => url.pathname === '/api/setup/state', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({
      initial: {complete: true, phase: 'finished', administrator: 'none'}, rerun: null, development_build: false,
      setup_preview: false, desktop: false, download_folder_chosen: true, suggested_download_folder: null}),
  }));
  const row = eta => ({...rated(9951, 5452595, eta && {held: false, ...eta}), name: 'Measured transfer', size_bytes: 1000000000});
  let rows = [row(V6_ETAS['0:05'])];
  await page.route(url => url.pathname === '/api/torrents', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({items: rows, total: rows.length})}));
  await page.goto('/');
  const measure = tbody => page.evaluate(tbody => {
    const tr = document.querySelector(`${tbody} tr[data-torrent-id="9951"]`);
    const eta = tr && tr.querySelector('[data-role="transfer-eta"]');
    if (!eta || !eta.getClientRects().length) return null;
    const range = document.createRange();
    range.selectNodeContents(eta);
    const text = range.getBoundingClientRect(), slot = eta.getBoundingClientRect();
    const rate = tr.querySelector('[data-role="transfer-rate"]').getBoundingClientRect();
    const rateSlot = tr.querySelector('.prog-rate-slot').getBoundingClientRect();
    return {text: [text.left, text.right], slot: [slot.left, slot.right],
            shown: rate.top >= rateSlot.top - 0.5 && rate.bottom <= rateSlot.bottom + 0.5 && rate.width > 0,
            rateRight: rate.right};
  }, tbody);
  let rated_ = 0;
  for (const locale of ['en', 'ar']) {
    if (locale === 'ar') await page.evaluate(() => window.DPI18n.setLocale('ar', {catalog: '/i18n/ar.js', dir: 'rtl'}));
    for (const [view, tbody] of [['torrents', '#t-tbody'], ['dashboard', '#dash-tbody']]) {
      await page.evaluate(view => nav(document.querySelector(`#sidebar .nav-item[data-view="${view}"]`)), view);
      for (const width of [1280, 780, 390]) {
        await resize(page, width);
        const seen = {};
        for (const [label, eta] of Object.entries(V6_ETAS)) {
          rows = [row(eta)];
          await page.evaluate(async view => { if (view === 'dashboard') await loadRecent(); else await loadTorrents(); }, view);
          seen[label] = await measure(tbody);
        }
        const where = `${tbody} ${locale} at ${width}px`;
        if (width < 780) {                                            // the handheld summary: no estimate, as in 1.0.11
          for (const label of Object.keys(V6_ETAS)) expect(seen[label], `${where}: ${label}`).toBeNull();
          continue;
        }
        // The estimate's text, edge for edge, where 724943e drew it.
        for (const [label, [left, right]] of Object.entries(V6_ETA_724943E[view][width][locale])) {
          expect(seen[label], `${where}: ${label}`).not.toBeNull();
          expect(Math.abs(seen[label].text[0] - left), `${where}: ${label} left`).toBeLessThanOrEqual(1);
          expect(Math.abs(seen[label].text[1] - right), `${where}: ${label} right`).toBeLessThanOrEqual(1);
        }
        const within = V6_WITHIN_RESERVE.map(label => seen[label]);
        // One reserved slot for every estimate under a day, as wide as "ETA 12:34:56".
        expect(Math.max(...within.map(s => s.slot[1] - s.slot[0])) - Math.min(...within.map(s => s.slot[1] - s.slot[0])), where).toBeLessThanOrEqual(0.5);
        expect(Math.abs((seen['12:34:56'].slot[1] - seen['12:34:56'].slot[0]) - (seen['12:34:56'].text[1] - seen['12:34:56'].text[0])), where).toBeLessThanOrEqual(0.5);
        if (!within[0].shown) continue;                               // no room for the rate here: set aside, as before
        rated_ += 1;
        expect(within.every(s => s.shown), where).toBe(true);
        // The rate does not move as the estimate goes from "ETA 0:05" to "ETA 12:34:56" (or "∞", "—").
        expect(Math.max(...within.map(s => s.rateRight)) - Math.min(...within.map(s => s.rateRight)), where).toBeLessThanOrEqual(0.5);
        // Close to the estimate: 8px left of its slot.
        for (const s of within) expect(Math.abs(s.slot[0] - s.rateRight - 8), where).toBeLessThanOrEqual(0.5);
      }
    }
  }
  expect(rated_).toBeGreaterThanOrEqual(4);
  await page.evaluate(() => window.DPI18n.setLocale('en'));
});
