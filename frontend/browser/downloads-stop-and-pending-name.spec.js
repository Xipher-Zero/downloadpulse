const { test, expect } = require('@playwright/test');
const fs = require('fs');
const path = require('path');

// DP 1.0.12 WS3. BEH-01: where the server says pausing a row now discards its
// progress (``pause_discards_progress``), Downloads and Download Activity show
// Stop instead of Pause; it asks first (Cancel does nothing) and then makes the
// same Pause. The in-app Pause All and bulk pause send ``confirm_restart`` and
// turn the server's ``restart_required`` answer into one confirmation with its
// count. UX-01: a provisional media title (``display_name_parts.form ===
// 'pending'``) is said in the page's language. Mocked rows and answers: no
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

function item(id, {status = 'downloading', discards = false, name = `Download ${id}`, parts = null} = {}) {
  return {
    id, name, display_name: name, display_name_parts: parts, status, presentation_status: status,
    presentation_label: status, presentation_badge_status: status, attention_required: false,
    progress: 40, active_execution_progress: null, active_execution_basis: null, size_bytes: 1000, source: 'manual',
    hash: '', label: '', created_at: '2026-12-06T00:00:00Z', current_source_identity: {kind: 'link'},
    providers: [], historical_providers: [], delivering_provider_ids: [], input_required: null,
    pause_discards_progress: discards,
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

test('a provisional media title is said in the page language, the site kept; a real title as given', async ({ page }) => {
  await isolateExternalFonts(page);
  await serve(page, [
    item(9911, {name: 'YouTube Download — Name Pending', parts: {form: 'pending', site: 'YouTube'}}),
    item(9912, {name: 'Media Download — Name Pending', parts: {form: 'pending', site: null}}),
    item(9913, {name: 'The Real Title.webm'}),
  ]);
  await page.goto('/');
  await openDownloads(page);
  const title = id => page.locator(`#t-tbody tr[data-torrent-id="${id}"] .t-name`);
  await expect(title(9911)).toHaveText('YouTube Download — Name Pending');
  await expect(title(9912)).toHaveText('Media Download — Name Pending');
  await expect(page.locator('#dash-tbody tr[data-torrent-id="9911"] .t-name')).toHaveCount(1);
  await page.evaluate(() => window.DPI18n.setLocale('fr', {catalog: '/i18n/fr.js'}));
  await openDownloads(page);
  await expect(title(9911)).toHaveText(FR['transfer.name.pending_site'].replace('{site}', 'YouTube'));
  await expect(title(9912)).toHaveText(FR['transfer.name.pending']);
  await expect(title(9913)).toHaveText('The Real Title.webm');
});
