const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');

/* "Also delete downloaded files": one optional checkbox in the removal
 * confirmation, unchecked every time it opens. Unchecked, a removal asks the
 * server for exactly what it always asked; checked, for the files too, and the
 * notice says what became of them. The list and every answer are served here:
 * no file and no transfer is touched. */

const transfer = id => ({id, name: `Synthetic ${id}`, hash: '', status: 'completed', progress: 100, size_bytes: 1024,
  created_at: '2026-09-04T12:00:00Z', source: 'direct_link', source_failure_count: 0, access: {destroy: true, delete_files: true}});

async function open(page, ids, answers = {}, access = {}) {
  let rows = ids.map(id => ({...transfer(id), access: access[id] || transfer(id).access}));
  const sent = {single: [], bulk: []};
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname.startsWith('/api/torrents'), route => {
    const request = route.request(), url = new URL(request.url());
    if (request.method() === 'DELETE') {
      sent.single.push(url.pathname + url.search);
      return route.fulfill({json: answers.single || {ok: true}});
    }
    if (url.pathname === '/api/torrents/bulk') {
      sent.bulk.push(request.postDataJSON());
      return route.fulfill({json: answers.bulk || {ok: rows.length, failed: 0, denied: 0, results: []}});
    }
    if (url.pathname === '/api/torrents') return route.fulfill({json: {items: rows, total: rows.length}});
    return route.fallback();
  });
  await page.goto('/');
  await page.locator('#sidebar .nav-item[data-view="torrents"]').click();
  await expect(page.locator('#view-torrents [data-torrent-id], #view-torrents tr[data-id]').first()).toBeVisible();
  await motionSettled(page, '#content');
  return sent;
}

const dialog = page => page.locator('.dp-modal-overlay .dp-modal-dialog[data-tone="danger"]');
const choice = page => dialog(page).getByRole('checkbox', {name: 'Also delete downloaded files', exact: true});
const remove = (page, id) => page.locator(`#view-torrents [data-torrent-id="${id}"] .dp-downloads-remove`).click();
const notice = page => page.locator('.toast').last();

// A session read the page started may still be in flight when a test ends:
// the routes are lifted without failing on it.
test.afterEach(async ({page}) => { await page.unrouteAll({behavior: 'ignoreErrors'}); });

test('unchecked, a removal asks for what it always did; the choice is never remembered', async ({page}) => {
  const sent = await open(page, [71, 72]);
  await remove(page, 71);
  await expect(choice(page)).not.toBeChecked();
  // The shared destructive dialog: Cancel, then the red action; Cancel holds focus.
  expect(await dialog(page).locator('.dp-modal-footer button').evaluateAll(nodes => nodes.map(node => node.className)))
    .toEqual([expect.stringContaining('btn-ghost'), expect.stringContaining('btn-danger')]);
  await expect(dialog(page).locator('[data-modal-cancel]')).toBeFocused();
  await dialog(page).getByText('Also delete downloaded files', {exact: true}).click();     // its words are its target
  await expect(choice(page)).toBeChecked();
  await dialog(page).locator('[data-modal-cancel]').click();
  await expect(dialog(page)).toHaveCount(0);
  expect(sent.single).toEqual([]);
  await remove(page, 71);
  await expect(choice(page)).not.toBeChecked();
  await dialog(page).locator('[data-modal-accept]').click();
  await expect.poll(() => sent.single).toEqual(['/api/torrents/71?remove_remote=true']);
  await expect(notice(page)).toContainText('Deleted');
});

test('checked by keyboard, one removal asks for the files and says what became of them', async ({page}) => {
  const sent = await open(page, [71], {single: {ok: true, files: {deleted: 2, missing: 0, kept: 1, failed: 0, pending: 0}}});
  await remove(page, 71);
  await choice(page).focus();
  await page.keyboard.press('Space');
  await expect(choice(page)).toBeChecked();
  if (process.env.DP_EVIDENCE_DIR) await page.screenshot({path: `${process.env.DP_EVIDENCE_DIR}/delete-files-dialog.png`});
  await dialog(page).locator('[data-modal-accept]').click();
  await expect.poll(() => sent.single).toEqual(['/api/torrents/71?remove_remote=true&delete_files=true']);
  await expect(notice(page)).toContainText('Download removed. 2 downloaded files deleted. '
    + '1 downloaded file was kept because it could not be confirmed safe to delete.');
});

test('a bulk removal carries the choice once and adds up every outcome', async ({page}) => {
  const sent = await open(page, [71, 72, 73, 74], {bulk: {ok: 2, failed: 1, denied: 1, results: [
    {id: 71, outcome: 'applied', files: {deleted: 1, missing: 0, kept: 0, failed: 0, pending: 0}},
    {id: 72, outcome: 'applied', files: {deleted: 0, missing: 1, kept: 0, failed: 0, pending: 1}},
    {id: 73, outcome: 'failed'}, {id: 74, outcome: 'denied'}]}});
  for (const id of [71, 72, 73, 74]) await page.locator(`#view-torrents .t-chk[data-id="${id}"]`).check();
  await page.locator('#view-torrents .dp-downloads-bulk-action--delete').click();
  await expect(dialog(page)).toContainText('Remove 4 downloads?');
  await choice(page).check();
  await dialog(page).locator('[data-modal-accept]').click();
  await expect.poll(() => sent.bulk).toEqual([{ids: [71, 72, 73, 74], action: 'delete', delete_files: true}]);
  await expect(notice(page)).toContainText('2 downloads removed. 1 download could not be removed. '
    + '1 download was not removed because another account still needs it or may also have requested its files. 1 downloaded file deleted. '
    + '1 downloaded file was already gone. 1 downloaded file is still waiting to be deleted.');
});

/* A User is offered the files only where the server says every selected
 * transfer's files may go (``access.delete_files``); the removal itself stays. */
test('a User is not offered files another account may have requested, alone or in a selection', async ({page}) => {
  // The server's own authority for this browser, without administration, in the bundle and the session.
  const user = authority => ({...authority, role: 'user', capabilities: authority.capabilities.filter(capability => capability !== 'administer')});
  await page.route(url => url.pathname === '/app.js', async route => {
    const marker = 'window.downloadPulseAuthority=Object.freeze(';
    const [head, rest] = (await (await route.fetch()).text()).split(marker), end = rest.indexOf(');');
    return route.fulfill({status: 200, contentType: 'application/javascript',
      body: head + marker + JSON.stringify(user(JSON.parse(rest.slice(0, end)))) + rest.slice(end)});
  });
  await page.route('**/api/auth/session', async route => route.fulfill({json: user(await (await route.fetch()).json())}));
  const sent = await open(page, [71, 72], {bulk: {ok: 1, failed: 0, denied: 1, results: [{id: 71, outcome: 'applied'}, {id: 72, outcome: 'denied'}]}},
    {72: {destroy: true, delete_files: false}});
  await remove(page, 71);
  await expect(choice(page)).toBeVisible();
  await dialog(page).locator('[data-modal-cancel]').click();
  await expect(dialog(page)).toHaveCount(0);
  await remove(page, 72);
  await expect(dialog(page)).toContainText('Remove download?');
  await expect(choice(page)).toHaveCount(0);
  await dialog(page).locator('[data-modal-cancel]').click();
  await expect(dialog(page)).toHaveCount(0);
  for (const id of [71, 72]) await page.locator(`#view-torrents .t-chk[data-id="${id}"]`).check();
  await page.locator('#view-torrents .dp-downloads-bulk-action--delete').click();
  await expect(dialog(page)).toContainText('Remove 2 downloads?');
  await expect(choice(page)).toHaveCount(0);
  await dialog(page).locator('[data-modal-accept]').click();
  await expect.poll(() => sent.bulk).toEqual([{ids: [71, 72], action: 'delete'}]);
  await expect(notice(page)).toContainText('1 download was not removed because another account still needs it.');
});

test('at 320 px the choice wraps inside the dialog, and another confirmation has none', async ({page}) => {
  await open(page, [71]);
  await remove(page, 71);
  await page.setViewportSize({width: 320, height: 720});
  const fits = await dialog(page).locator('.dp-modal-option').evaluate(node => {
    const box = node.getBoundingClientRect(), body = node.closest('.dp-modal-body').getBoundingClientRect();
    return box.left >= body.left && box.right <= body.right && node.scrollWidth <= node.clientWidth;
  });
  expect(fits).toBe(true);
  await dialog(page).locator('[data-modal-cancel]').click();
  await expect(dialog(page)).toHaveCount(0);
  await page.evaluate(() => { void window.DPSettingsModal.confirm({title: 'Other', message: 'Other', tone: 'danger'}); });
  await expect(dialog(page)).toBeVisible();
  await expect(dialog(page).getByRole('checkbox')).toHaveCount(0);
});
