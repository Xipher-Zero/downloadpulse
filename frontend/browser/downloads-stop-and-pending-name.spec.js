const { test, expect } = require('@playwright/test');
const fs = require('fs');
const path = require('path');

// DP 1.0.12 WS3. BEH-01: where the server says pausing a row now discards its
// progress (``pause_discards_progress``), Downloads and Download Activity show
// Stop instead of Pause; it asks first (Cancel does nothing) and then makes the
// same Pause. The in-app Pause All and bulk pause send ``confirm_restart`` and
// turn the server's ``restart_required`` answer into one confirmation with its
// count. UX-01: a provisional media title (``display_name_parts.form ===
// 'pending'``, or ``'unavailable'`` once reading it has stopped, 1.0.15) is
// said in the page's language. Mocked rows and answers: no
// backend state is read or written.

const FR = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'static', 'i18n', 'fr.json'), 'utf8')).messages;

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
}

function observeRuntime(page) {
  const errors = [];
  page.on('pageerror', error => errors.push(`pageerror: ${error.message}`));
  page.on('console', message => { if (message.type() === 'error') errors.push(`console: ${message.text()}`); });
  return errors;
}

function item(id, {status = 'downloading', discards = false, restarts = false, name = `Download ${id}`, parts = null} = {}) {
  return {
    id, name, display_name: name, display_name_parts: parts, status, presentation_status: status,
    presentation_label: status, presentation_badge_status: status, attention_required: false,
    progress: 40, active_execution_progress: null, active_execution_basis: null, size_bytes: 1000, source: 'manual',
    hash: '', label: '', created_at: '2026-12-06T00:00:00Z', current_source_identity: {kind: 'link'},
    providers: [], historical_providers: [], delivering_provider_ids: [], input_required: null,
    pause_discards_progress: discards, resume_restarts: restarts,
  };
}

const ROWS = [item(9901, {discards: true}), item(9902), item(9903, {status: 'queued'})];

async function serve(page, rows = ROWS) {
  const calls = [];
  // A finished installation (the one setup-state read), so no first-run wizard covers the lists.
  await page.route(url => url.pathname === '/api/setup/state', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({
      initial: {complete: true, phase: 'finished', administrator: 'none'}, rerun: null, development_build: false,
      setup_preview: false, desktop: false, download_folder_chosen: true, suggested_download_folder: null}),
  }));
  await page.route(url => url.pathname === '/api/torrents', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({items: rows, total: rows.length}),
  }));
  await page.route(url => /^\/api\/torrents\/\d+\/pause$/.test(url.pathname), route => {
    calls.push(new URL(route.request().url()).pathname);
    return route.fulfill({status: 200, contentType: 'application/json', body: '{"ok":true}'});
  });
  return calls;
}

async function openDownloads(page) {
  await page.evaluate(async () => {
    nav(document.querySelector('#sidebar .nav-item[data-view="torrents"]'));
    await loadTorrents();
  });
}

const action = (page, body, id) => page.locator(`#${body} tr[data-torrent-id="${id}"] .actions button`).first();

for (const [surface, body, open] of [['Downloads', 't-tbody', openDownloads], ['Download Activity', 'dash-tbody', async () => {}]]) {
  test(`${surface}: Stop only where pausing discards progress; Cancel does nothing, Confirm is the same Pause`, async ({ page }) => {
    await isolateExternalFonts(page);
    const errors = observeRuntime(page);
    const calls = await serve(page);
    await page.goto('/');
    await open(page);
    // Stop with its own glyph and words; ordinary rows keep Pause, a queued video keeps Pause.
    await expect(action(page, body, 9901)).toHaveAttribute('data-dp-click', 'stopT');
    await expect(action(page, body, 9901)).toHaveText('Stop');
    await expect(action(page, body, 9901)).toHaveAttribute('data-tooltip', /cannot resume/);
    await expect(action(page, body, 9901).locator('svg[data-dp-lucide="stop"]')).toHaveCount(1);
    for (const id of [9902, 9903]) {
      await expect(action(page, body, id)).toHaveAttribute('data-dp-click', 'pauseT');
      await expect(action(page, body, id)).toHaveText('Pause');
    }

    await action(page, body, 9901).click();
    const dialog = page.getByRole('alertdialog');
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText('This download cannot be resumed. Stopping it will discard its current download progress.');
    await expect(dialog).toHaveAttribute('data-tone', 'danger');
    await dialog.getByRole('button', {name: 'Cancel'}).click();
    await expect(dialog).toHaveCount(0);
    expect(calls).toEqual([]);

    await action(page, body, 9901).click();
    await page.getByRole('alertdialog').getByRole('button', {name: 'Stop Download'}).click();
    await expect.poll(() => calls).toEqual(['/api/torrents/9901/pause']);
    expect(errors).toEqual([]);
  });
}

function refusal(attempts) {
  return {status: 409, contentType: 'application/json', body: JSON.stringify({detail: {
    confirmation: 'restart_required', changed: false, code: 'processing.pause_restart_required',
    params: {count: attempts.length}, message: 'Pausing restarts active downloads that cannot resume; nothing was paused.',
    transfers: attempts.map((attempt, index) => ({transfer_id: 9901 + index, attempt_ids: [attempt], name: 'watch'})),
  }})};
}

/* V5 (1.0.12 validation): Stop wears Pause's yellow (the pause family), and
 * once a Stop has discarded the progress (``resume_restarts``) the paused
 * row's Resume says Restart -- green, the same Resume, at once, no dialog. */
const material = el => { const s = getComputedStyle(el); return [s.backgroundImage, s.backgroundColor, s.borderColor, s.color].join('|'); };
/* Two rows' first actions read in one page task, from the same render: a list repaint (each
 * /api/torrents answer rebuilds the body) between two separate reads could leave one read on a
 * removed button, whose computed style is empty. Both must be in the document when read. */
const materials = (page, body, ids) => page.evaluate(([body, ids, material]) => {
  const read = eval(material);
  return ids.map(id => {
    const button = document.querySelector(`#${body} tr[data-torrent-id="${id}"] .actions button`);
    return button?.isConnected ? read(button) : `row ${id}: no action in the document`;
  });
}, [body, ids, `(${material.toString()})`]);
for (const [surface, body, open] of [['Downloads', 't-tbody', openDownloads], ['Download Activity', 'dash-tbody', async () => {}]]) {
  test(`${surface}: Stop is yellow like Pause; after a discarding Stop, Resume says Restart and starts at once`, async ({ page }) => {
    await isolateExternalFonts(page);
    const errors = observeRuntime(page);
    const rows = [item(9911, {discards: true}), item(9912), item(9913, {status: 'paused', restarts: true}),
                  item(9914, {status: 'paused'})];
    await serve(page, rows);
    const resumed = [];
    await page.route(url => /^\/api\/torrents\/\d+\/resume$/.test(url.pathname), route => {
      resumed.push(new URL(route.request().url()).pathname);
      return route.fulfill({status: 200, contentType: 'application/json', body: '{"ok":true}'});
    });
    await page.setViewportSize({width: 1920, height: 900});
    await page.goto('/');
    await open(page);
    // Settled colours, not a theme change's transition frames.
    await page.addStyleTag({content: '*, *::before, *::after { transition: none !important; }'});
    for (const theme of ['dark', 'light']) {
      await page.evaluate(light => document.body.classList.toggle('light', light), theme === 'light');
      const stop = action(page, body, 9911), pause = action(page, body, 9912);
      await expect(stop).toHaveAttribute('data-dp-click', 'stopT');
      await expect(pause).toHaveAttribute('data-dp-click', 'pauseT');
      const [stopMaterial, pauseMaterial, restartMaterial, resumeMaterial] = await materials(page, body, [9911, 9912, 9913, 9914]);
      expect(pauseMaterial, `${theme} Pause is painted`).toMatch(/gradient|rgb/);
      expect(stopMaterial, `${theme} Stop`).toBe(pauseMaterial);
      expect(resumeMaterial, `${theme} Resume is painted`).toMatch(/gradient|rgb/);
      expect(restartMaterial, `${theme} Restart`).toBe(resumeMaterial);
    }
    // Restart: its own word and tooltip; the plain paused row keeps Resume.
    const restart = action(page, body, 9913);
    await expect(restart).toHaveAttribute('data-dp-click', 'resumeT');
    await expect(restart).toHaveAttribute('data-dp-restart', 'true');
    await expect(restart).toHaveAccessibleName('Restart');
    await expect(restart).toHaveAttribute('data-tooltip', /from the beginning/);
    // Restart's glyph is the rotate (refresh) mark, Resume keeps play.
    await expect(restart.locator('svg[data-dp-lucide="refresh"]')).toHaveCount(1);
    await expect(action(page, body, 9914).locator('svg[data-dp-lucide="play"]')).toHaveCount(1);
    await expect(action(page, body, 9914)).toHaveAccessibleName('Resume');
    await expect(action(page, body, 9914)).not.toHaveAttribute('data-dp-restart', 'true');
    // At once: no confirmation, one Resume request.
    await restart.click();
    await expect.poll(() => resumed).toEqual(['/api/torrents/9913/resume']);
    await expect(page.locator('.dp-settings-modal, [role="dialog"]:visible, [role="alertdialog"]:visible')).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

test('Pause All asks first with the count the server gave; Cancel pauses nothing, Confirm sends the attempts', async ({ page }) => {
  await isolateExternalFonts(page);
  const errors = observeRuntime(page);
  await serve(page);
  const bodies = [];
  await page.route(url => url.pathname === '/api/processing/pause', route => {
    const body = route.request().postDataJSON();
    bodies.push(body);
    return route.fulfill(body.confirm_restart.length ? {status: 200, contentType: 'application/json',
      body: JSON.stringify({ok: true, paused: true, count: 3, failed: 0})} : refusal(['a1', 'a2']));
  });
  await page.goto('/');
  await page.locator('#btn-pause-all').click();
  const dialog = page.getByRole('alertdialog');
  await expect(dialog).toContainText('2 downloads cannot be resumed and will restart from the beginning.');
  // The title follows the count too (processing.pause_restart.title, an ICU plural): two downloads, said with their number.
  await expect(dialog).toHaveAccessibleName('2 Downloads Will Restart');
  await dialog.getByRole('button', {name: 'Cancel'}).click();
  expect(bodies).toEqual([{confirm_restart: []}]);
  await expect(page.locator('#btn-pause-all')).toBeVisible();

  await page.locator('#btn-pause-all').click();
  await page.getByRole('alertdialog').getByRole('button', {name: 'Pause Anyway'}).click();
  await expect.poll(() => bodies.length).toBe(3);
  expect(bodies[2]).toEqual({confirm_restart: ['a1', 'a2']});
  // The browser's own network line for each expected 409 answer is not a page error.
  expect(errors.filter(line => !line.includes('status of 409'))).toEqual([]);
});

test('bulk Pause asks the same, for the selection, with one download said in the singular', async ({ page }) => {
  await isolateExternalFonts(page);
  await serve(page);
  const bodies = [];
  await page.route(url => url.pathname === '/api/torrents/bulk', route => {
    const body = route.request().postDataJSON();
    bodies.push(body);
    return route.fulfill(body.confirm_restart.length ? {status: 200, contentType: 'application/json',
      body: JSON.stringify({ok: 1, failed: 0, denied: 0, results: []})} : refusal(['a1']));
  });
  await page.goto('/');
  await openDownloads(page);
  await page.locator('#t-tbody tr[data-torrent-id="9901"] .t-chk').check();
  await page.locator('[data-dp-click="bulkPause"]').click();
  await expect(page.getByRole('alertdialog')).toContainText('1 download cannot be resumed and will restart from the beginning. Pausing it will discard');
  // One download: the title in the singular, never "Downloads Will Restart".
  await expect(page.getByRole('alertdialog')).toHaveAccessibleName('Download Will Restart');
  await page.getByRole('alertdialog').getByRole('button', {name: 'Pause Anyway'}).click();
  await expect.poll(() => bodies.length).toBe(2);
  expect(bodies).toEqual([{ids: [9901], action: 'pause', confirm_restart: []},
                          {ids: [9901], action: 'pause', confirm_restart: ['a1']}]);
});

test('a provisional or unavailable media title is said in the page language, the site kept; a real title as given', async ({ page }) => {
  await isolateExternalFonts(page);
  await serve(page, [
    item(9911, {name: 'YouTube Download (Name Pending)', parts: {form: 'pending', site: 'YouTube'}}),
    item(9912, {name: 'Media Download (Name Pending)', parts: {form: 'pending', site: null}}),
    item(9913, {name: 'The Real Title.webm'}),
    item(9914, {name: 'YouTube Download (Name Unavailable)', parts: {form: 'unavailable', site: 'YouTube'}}),
    item(9915, {name: 'Media Download (Name Unavailable)', parts: {form: 'unavailable', site: null}}),
  ]);
  await page.goto('/');
  await openDownloads(page);
  const title = id => page.locator(`#t-tbody tr[data-torrent-id="${id}"] .t-name`);
  await expect(title(9911)).toHaveText('YouTube Download (Name Pending)');
  await expect(title(9912)).toHaveText('Media Download (Name Pending)');
  await expect(title(9914)).toHaveText('YouTube Download (Name Unavailable)');
  await expect(title(9915)).toHaveText('Media Download (Name Unavailable)');
  await expect(page.locator('#dash-tbody tr[data-torrent-id="9911"] .t-name')).toHaveCount(1);
  await page.evaluate(() => window.DPI18n.setLocale('fr', {catalog: '/i18n/fr.js'}));
  await openDownloads(page);
  await expect(title(9911)).toHaveText(FR['transfer.name.pending_site'].replace('{site}', 'YouTube'));
  await expect(title(9912)).toHaveText(FR['transfer.name.pending']);
  await expect(title(9914)).toHaveText(FR['transfer.name.unavailable_site'].replace('{site}', 'YouTube'));
  await expect(title(9915)).toHaveText(FR['transfer.name.unavailable']);
  await expect(title(9913)).toHaveText('The Real Title.webm');
  // Live again, into the pseudo locale: every provisional title is the
  // catalog's own (marked), the site kept as given; a real title is never touched.
  await page.evaluate(() => window.DPI18n.setLocale('en-XA'));
  await openDownloads(page);
  const said = (key, site) => page.evaluate(([k, s]) => window.DPI18n.t(k, s ? {site: s} : {}), [key, site]);
  for (const [id, key, site] of [[9911, 'transfer.name.pending_site', 'YouTube'], [9912, 'transfer.name.pending', null],
                                 [9914, 'transfer.name.unavailable_site', 'YouTube'], [9915, 'transfer.name.unavailable', null]]) {
    const words = await said(key, site);
    expect(words).toMatch(/^⟦.*⟧$/);
    if (site) expect(words).toContain(site);
    await expect(title(id)).toHaveText(words);
  }
  await expect(title(9913)).toHaveText('The Real Title.webm');
});
