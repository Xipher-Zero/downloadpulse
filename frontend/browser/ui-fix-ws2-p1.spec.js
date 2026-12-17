const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');
const { settingsAtRest } = require('./settings-at-rest');

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({
    status: 200,
    contentType: 'text/css',
    body: '',
  }));
}

function transfer(id, name, status = 'downloading', progress = 10) {
  return {
    id,
    name,
    hash: `fixture-hash-${id}-0123456789abcdef`,
    status,
    progress,
    size_bytes: 1024 * 1024 * id,
    created_at: '2026-09-04T12:00:00Z',
    completed_at: null,
    source: 'direct_link',
    label: null,
    current_provider_id: 'general_http',
    current_provider_name: 'HTTP & HTTPS',
    delivering_provider_id: null,
    delivering_provider_name: null,
    active_provider_id: 'general_http',
    active_provider_name: 'HTTP & HTTPS',
    provider_provenance_status: 'known',
    extraction_status: null,
    source_failure_count: 0,
  };
}

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

async function installDownloadsFixture(page, initialDownloads) {
  let downloads = clone(initialDownloads);
  let bulkFailIds = new Set();
  let singleFailIds = new Set();
  let listHold = null;
  const requests = {bulk: [], singleDelete: []};

  await page.route('**/api/torrents**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();

    if (url.pathname === '/api/torrents/bulk' && method === 'POST') {
      const body = request.postDataJSON() || {};
      const ids = Array.isArray(body.ids) ? body.ids.map(Number) : [];
      requests.bulk.push({ids: [...ids], action: body.action});
      if (body.action === 'delete') {
        const failed = ids.filter(id => bulkFailIds.has(id));
        const succeeded = ids.filter(id => !bulkFailIds.has(id));
        downloads = downloads.filter(item => !succeeded.includes(Number(item.id)));
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ok: succeeded.length, failed: failed.length}),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ok: ids.length, failed: 0}),
      });
    }

    const itemMatch = url.pathname.match(/^\/api\/torrents\/(\d+)$/);
    if (itemMatch && method === 'DELETE') {
      const id = Number(itemMatch[1]);
      requests.singleDelete.push(id);
      if (singleFailIds.has(id)) {
        return route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({detail: 'fixture removal failure'}),
        });
      }
      downloads = downloads.filter(item => Number(item.id) !== id);
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ok: true}),
      });
    }

    if (itemMatch && method === 'GET') {
      const id = Number(itemMatch[1]);
      const item = downloads.find(candidate => Number(candidate.id) === id);
      return route.fulfill({
        status: item ? 200 : 404,
        contentType: 'application/json',
        body: JSON.stringify(item ? clone(item) : {detail: 'not found'}),
      });
    }

    if (url.pathname === '/api/torrents' && method === 'GET') {
      if (listHold && url.searchParams.has('offset')) {
        listHold.markParked();
        await listHold.promise;
      }
      const status = String(url.searchParams.get('status') || '').trim();
      const search = String(url.searchParams.get('search') || '').trim().toLowerCase();
      const limit = Math.max(1, Number(url.searchParams.get('limit')) || 25);
      const offset = Math.max(0, Number(url.searchParams.get('offset')) || 0);
      let filtered = downloads.filter(item => !status || item.status === status);
      if (search) filtered = filtered.filter(item => String(item.name || '').toLowerCase().includes(search));
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({items: clone(filtered.slice(offset, offset + limit)), total: filtered.length}),
      });
    }

    return route.fallback();
  });

  return {
    setDownloads(value) { downloads = clone(value); },
    setBulkFailures(ids) { bulkFailIds = new Set(ids.map(Number)); },
    setSingleFailures(ids) { singleFailIds = new Set(ids.map(Number)); },
    snapshot() { return {downloads: clone(downloads), requests: clone(requests)}; },
    // Parks every Downloads-owned bounded list read (the only one carrying `offset`) while held.
    // `parked` resolves when the first such read is parked; the owner's coalesced refresh runs one
    // fetch+render at a time, so a parked read proves every earlier refresh has already rendered
    // and none can render again until `release()` is called.
    holdListReads() {
      let release;
      let markParked;
      const hold = {
        promise: new Promise(resolve => { release = resolve; }),
        parked: new Promise(resolve => { markParked = resolve; }),
        markParked: () => markParked(),
      };
      listHold = hold;
      return {
        parked: hold.parked,
        release: () => {
          if (listHold === hold) listHold = null;
          release();
        },
      };
    },
  };
}

async function openDownloads(page) {
  await page.locator('#sidebar .nav-item[data-view="torrents"]').click();
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  await expect(page.locator('#page-title')).toHaveText('Downloads');
  await expect(page.locator('#t-tbody .dp-downloads-detail-row').first()).toBeVisible();
  await motionSettled(page, '#content');
}

const rowCheckbox = (page, id) => page.locator(`.t-chk[data-id="${id}"]`);
const row = (page, id) => page.locator(`.dp-downloads-detail-row[data-torrent-id="${id}"]`);
const accept = page => page.locator('[data-modal-accept]');
const cancel = page => page.locator('[data-modal-cancel]');

async function selectedIds(page) {
  // Observable checkbox-checked state, not private module state: syncDownloadSelectionUi()
  // keeps every rendered .t-chk's `checked` attribute in lockstep with selection.
  return page.evaluate(() =>
    [...document.querySelectorAll('.t-chk:checked')].map(el => Number(el.dataset.id)).sort((a, b) => a - b)
  );
}

async function installNativeDialogWatch(page) {
  const dialogs = [];
  page.on('dialog', dialog => {
    dialogs.push(`${dialog.type()}:${dialog.message()}`);
    dialog.dismiss().catch(() => {});
  });
  return dialogs;
}

async function refreshDownloads(page) {
  await page.evaluate(() => loadTorrents());
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
}

async function expectModalInsideViewport(page) {
  const box = await page.locator('.dp-modal-dialog').boundingBox();
  const viewport = page.viewportSize();
  expect(box).not.toBeNull();
  expect(viewport).not.toBeNull();
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.y).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
  expect(box.y + box.height).toBeLessThanOrEqual(viewport.height);
}

test('WS2-P1 stable selection survives refresh, object replacement, status/progress changes, reorder, and partial disappearance', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [
    transfer(1, 'Alpha', 'downloading', 10),
    transfer(2, 'Beta', 'paused', 0),
    transfer(3, 'Gamma', 'ready', 0),
  ]);
  await page.goto('/');
  await openDownloads(page);

  await rowCheckbox(page, 1).check();
  await rowCheckbox(page, 2).check();
  expect(await selectedIds(page)).toEqual([1, 2]);
  await expect(page.locator('#bulk-count')).toHaveText('2 Selected');
  expect(await page.locator('#chk-all').evaluate(el => el.indeterminate)).toBe(true);

  fixture.setDownloads([
    transfer(3, 'Gamma', 'ready', 0),
    transfer(1, 'Alpha', 'paused', 37),
    transfer(2, 'Beta', 'downloading', 51),
  ]);
  await refreshDownloads(page);
  await expect(rowCheckbox(page, 1)).toBeChecked();
  await expect(rowCheckbox(page, 2)).toBeChecked();
  await expect(rowCheckbox(page, 3)).not.toBeChecked();

  fixture.setDownloads([
    transfer(2, 'Beta', 'paused', 0),
    transfer(3, 'Gamma', 'ready', 0),
  ]);
  await refreshDownloads(page);
  await expect(row(page, 1)).toHaveCount(0);
  await expect(rowCheckbox(page, 2)).toBeChecked();
  expect(await selectedIds(page)).toEqual([2]);
  await expect(page.locator('#bulk-count')).toHaveText('1 Selected');
});

test('WS2-P1 select-all and individual changes mutate the stable-ID owner, while filter and search reset scope', async ({ page }) => {
  await isolateExternalFonts(page);
  await installDownloadsFixture(page, [
    transfer(1, 'Alpha'),
    transfer(2, 'Beta', 'paused', 0),
    transfer(3, 'Gamma'),
  ]);
  await page.goto('/');
  await openDownloads(page);

  await page.locator('#chk-all').check();
  expect(await selectedIds(page)).toEqual([1, 2, 3]);
  await expect(page.locator('#chk-all')).toBeChecked();
  await rowCheckbox(page, 2).uncheck();
  expect(await selectedIds(page)).toEqual([1, 3]);
  expect(await page.locator('#chk-all').evaluate(el => el.indeterminate)).toBe(true);

  await page.locator('#view-torrents .ftab[data-dp-status="paused"]').click();
  expect(await selectedIds(page)).toEqual([]);
  await expect(rowCheckbox(page, 2)).not.toBeChecked();

  await page.locator('#view-torrents .ftab[data-dp-status=""]').click();
  await rowCheckbox(page, 1).check();
  await page.locator('#torrent-search').fill('Beta');
  await expect.poll(() => selectedIds(page)).toEqual([]);
  await expect(rowCheckbox(page, 2)).toBeVisible();
});

test('WS2-P1 bulk Remove uses the canonical app modal, restores focus, supports Escape/themes, and never opens a native dialog', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha')]);
  const dialogs = await installNativeDialogWatch(page);
  await page.setViewportSize({width: 1280, height: 800});
  await page.goto('/');
  await openDownloads(page);
  await rowCheckbox(page, 1).check();
  const remove = page.locator('.dp-downloads-bulk-action--delete');

  await remove.click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  await expect(accept(page)).toHaveClass(/\bbtn-danger\b/);
  await expect(accept(page)).toHaveText('Remove');
  await expect(cancel(page)).toHaveText('Cancel');
  await expectModalInsideViewport(page);
  await cancel(page).click();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  await expect(remove).toBeFocused();
  expect(fixture.snapshot().requests.bulk).toEqual([]);

  await remove.click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  await expect(cancel(page)).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  await expect(remove).toBeFocused();

  await page.locator('#theme-toggle').click();
  expect(await page.evaluate(() => document.body.classList.contains('light'))).toBe(true);
  await page.setViewportSize({width: 1440, height: 900});
  await remove.click();
  await expectModalInsideViewport(page);
  await cancel(page).click();
  expect(dialogs).toEqual([]);
});

test('WS2-P1 bulk Remove captures its stable targets once, rejects double-confirm, and does not leak targets between repeated removals', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta')]);
  const dialogs = await installNativeDialogWatch(page);
  await page.goto('/');
  await openDownloads(page);

  await rowCheckbox(page, 1).check();
  await page.locator('.dp-downloads-bulk-action--delete').click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  await page.evaluate(() => {
    const alpha = document.querySelector('.t-chk[data-id="1"]');
    const beta = document.querySelector('.t-chk[data-id="2"]');
    // The dialog is modal, so no pointer or key reaches the rows: each checkbox is set and
    // fires its own change event, through the rows' delegated action (a click's path).
    alpha.checked = false;
    alpha.dispatchEvent(new Event('change', {bubbles: true}));
    beta.checked = true;
    beta.dispatchEvent(new Event('change', {bubbles: true}));
  });
  expect(await selectedIds(page)).toEqual([2]);

  await accept(page).evaluate(button => {
    button.click();
    button.click();
  });
  await expect.poll(() => fixture.snapshot().requests.bulk.length).toBe(1);
  expect(fixture.snapshot().requests.bulk[0]).toEqual({ids: [1], action: 'delete'});
  await expect(row(page, 1)).toHaveCount(0);
  // The completed removal ends the selection session; the next removal is a
  // fresh selection whose targets are captured again.
  await expect(rowCheckbox(page, 2)).not.toBeChecked();
  expect(await selectedIds(page)).toEqual([]);
  await rowCheckbox(page, 2).check();

  await page.locator('.dp-downloads-bulk-action--delete').click();
  await accept(page).click();
  await expect.poll(() => fixture.snapshot().requests.bulk.length).toBe(2);
  expect(fixture.snapshot().requests.bulk[1]).toEqual({ids: [2], action: 'delete'});
  await expect(row(page, 2)).toHaveCount(0);
  expect(await selectedIds(page)).toEqual([]);
  expect(dialogs).toEqual([]);
});

test('WS2-P1 failed bulk Remove preserves the failed stable selection for retry', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha')]);
  fixture.setBulkFailures([1]);
  await page.goto('/');
  await openDownloads(page);

  await rowCheckbox(page, 1).check();
  await page.locator('.dp-downloads-bulk-action--delete').click();
  await accept(page).click();
  await expect.poll(() => fixture.snapshot().requests.bulk.length).toBe(1);
  await expect(rowCheckbox(page, 1)).toBeChecked();
  expect(await selectedIds(page)).toEqual([1]);
  await expect(page.locator('#bulk-count')).toHaveText('1 Selected');
});

test('WS2-P1 single-row Remove uses the same canonical modal and existing DELETE only after confirmation', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha')]);
  const dialogs = await installNativeDialogWatch(page);
  await page.goto('/');
  await openDownloads(page);

  const remove = row(page, 1).locator('button.btn-danger');
  // No refresh is parked: the dialog owner restores focus correctly whether or not a list refresh
  // replaced the row control while the dialog was open (see the dedicated refresh-landing tests below).
  await remove.click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  await cancel(page).click();
  expect(fixture.snapshot().requests.singleDelete).toEqual([]);
  await expect(remove).toBeFocused();

  await remove.click();
  await accept(page).click();
  await expect.poll(() => fixture.snapshot().requests.singleDelete).toEqual([1]);
  await expect(row(page, 1)).toHaveCount(0);
  expect(dialogs).toEqual([]);
});

// ── Canonical modal focus lifecycle (Canonical Release Remediation, Workstream A) ──────────────────────
// No list reads are parked below: a refresh is allowed to land, and replace the row controls, while the
// dialog is open. The focus contract belongs to the dialog owner's settlement boundary, not to timing luck.

test('WS2-P1 Cancel and Escape restore focus to the replacement of the initiating row control when a refresh lands while the dialog is open', async ({ page }) => {
  await isolateExternalFonts(page);
  await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta')]);
  await page.goto('/');
  await openDownloads(page);

  const remove = row(page, 2).locator('button.btn-danger');
  for (const dismiss of ['cancel', 'escape']) {
    await remove.click();
    await expect(page.locator('.dp-modal-overlay')).toBeVisible();
    await expect(cancel(page)).toBeFocused();

    const original = await remove.elementHandle();
    await page.evaluate(() => loadTorrents());
    expect(await original.evaluate(node => node.isConnected)).toBe(false);

    if (dismiss === 'cancel') await cancel(page).click();
    else await page.keyboard.press('Escape');
    await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
    await expect(remove).toBeFocused();
    // The equivalent control of the SAME row -- never a different row's destructive button.
    expect(await page.evaluate(() => document.activeElement.closest('[data-torrent-id]')?.dataset.torrentId)).toBe('2');
    expect(await page.evaluate(() => document.body.classList.contains('dp-modal-open'))).toBe(false);
  }
});

test('WS2-P1 when the initiating row disappears while the dialog is open, Cancel lands on a surviving control, never <body>', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta')]);
  await page.goto('/');
  await openDownloads(page);

  await row(page, 1).locator('button.btn-danger').click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  fixture.setDownloads([transfer(2, 'Beta')]);
  await page.evaluate(() => loadTorrents());
  await expect(row(page, 1)).toHaveCount(0);

  await cancel(page).click();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  const landed = await page.evaluate(() => ({
    onBody: document.activeElement === document.body,
    insideDownloads: !!document.activeElement.closest('#view-torrents'),
  }));
  expect(landed).toEqual({onBody: false, insideDownloads: true});
});

test('WS2-P1 a confirmed removal leaves focus on a deliberate surviving control; a failed removal keeps the retry control focused', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta'), transfer(3, 'Gamma')]);
  await page.goto('/');
  await openDownloads(page);
  const search = page.locator('#torrent-search');

  // Single-row success: the row is gone; focus moves to the list toolbar, which no refresh replaces.
  await row(page, 1).locator('button.btn-danger').click();
  await accept(page).click();
  await expect(row(page, 1)).toHaveCount(0);
  await expect(search).toBeFocused();

  // Single-row failure: the row and its control survive; focus stays on the retryable control. The owner's
  // unrelated background list refresh is parked for this interaction (the failure path performs no list read),
  // because a refresh replaces every row control and is not part of the dialog's focus contract.
  fixture.setSingleFailures([2]);
  const listReads = fixture.holdListReads();
  try {
    await page.evaluate(() => { loadTorrents(); });
    await listReads.parked;
    await row(page, 2).locator('button.btn-danger').click();
    await accept(page).click();
    await expect.poll(() => fixture.snapshot().requests.singleDelete).toEqual([1, 2]);
    await expect(row(page, 2).locator('button.btn-danger')).toBeEnabled();
    await expect(row(page, 2).locator('button.btn-danger')).toBeFocused();
  } finally {
    listReads.release();
  }

  // Bulk success: the bulk bar leaves with the selection; focus lands on the toolbar search field.
  await rowCheckbox(page, 3).check();
  await page.locator('.dp-downloads-bulk-action--delete').click();
  await accept(page).click();
  await expect(row(page, 3)).toHaveCount(0);
  await expect(search).toBeFocused();

  // Nothing survives: the same stable toolbar control holds focus.
  fixture.setSingleFailures([]);
  await row(page, 2).locator('button.btn-danger').click();
  await accept(page).click();
  await expect(page.locator('#t-tbody .dp-downloads-detail-row')).toHaveCount(0);
  await expect(search).toBeFocused();
});

test('WS2-P1 focus the operator moves while a removal is still settling is left where they put it', async ({ page }) => {
  // The removal's list reload is held, so it settles only after the confirmation has gone and the operator
  // has deliberately moved focus to a stable control; that choice is never overridden.
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta')]);
  await page.goto('/');
  await openDownloads(page);
  const chosen = page.locator('.nav-item[data-view="torrents"]');
  const listReads = fixture.holdListReads();
  try {
    await row(page, 1).locator('button.btn-danger').click();
    await accept(page).click();
    await expect.poll(() => fixture.snapshot().requests.singleDelete).toEqual([1]);
    await listReads.parked;                                          // the removal waits on its reload
    await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);  // the confirmation has gone
    await chosen.focus();
    await expect(chosen).toBeFocused();
  } finally {
    listReads.release();
  }
  await expect(row(page, 1)).toHaveCount(0);                         // the removal has now settled
  await expect(chosen).toBeFocused();                                // ...and left the operator's choice alone
});

test('WS2-P1 a removal is complete only once its focus has settled: the caller and the bulk notification follow it', async ({ page }) => {
  await isolateExternalFonts(page);
  await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta'), transfer(3, 'Gamma')]);
  await page.goto('/');
  await openDownloads(page);
  // Bulk: where focus is at the moment the settled notification is sent.
  await page.evaluate(() => {
    window.__dpBulkSettledFocus = null;
    document.addEventListener('downloadpulse:downloads-bulk-action-settled', () => {
      window.__dpBulkSettledFocus = document.activeElement?.id || document.activeElement?.tagName;
    }, {once: true});
  });
  await rowCheckbox(page, 3).check();
  await page.locator('.dp-downloads-bulk-action--delete').click();
  await accept(page).click();
  await expect.poll(() => page.evaluate(() => window.__dpBulkSettledFocus)).not.toBeNull();
  expect(await page.evaluate(() => window.__dpBulkSettledFocus)).toBe('torrent-search');
  // Single row, through its real Remove: where focus is when its settled notification is sent.
  await page.evaluate(() => {
    window.__dpRemovalExit = null;
    document.addEventListener('downloadpulse:downloads-delete-settled', event => {
      window.__dpRemovalExit = {id: event.detail?.id, focus: document.activeElement?.id || document.activeElement?.tagName};
    }, {once: true});
  });
  await row(page, 1).locator('button.btn-danger').click();
  await accept(page).click();
  await expect.poll(() => page.evaluate(() => window.__dpRemovalExit)).not.toBeNull();
  expect(await page.evaluate(() => window.__dpRemovalExit)).toEqual({id: 1, focus: 'torrent-search'});
});

test('WS2-P1 repeated open/cancel/confirm cycles settle exactly once, never leak a prior target, and always clear the body modal state', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installDownloadsFixture(page, [transfer(1, 'Alpha'), transfer(2, 'Beta')]);
  await page.goto('/');
  await openDownloads(page);

  // Open from row 1, dismiss; open from row 2, dismiss: each restores ITS OWN initiator, not the earlier one.
  for (const id of [1, 2, 1, 2]) {
    const remove = row(page, id).locator('button.btn-danger');
    await remove.click();
    await expect(page.locator('.dp-modal-overlay')).toHaveCount(1);
    await page.keyboard.press('Escape');
    await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
    await expect(remove).toBeFocused();
    expect(await page.evaluate(() => document.body.classList.contains('dp-modal-open'))).toBe(false);
  }
  expect(fixture.snapshot().requests.singleDelete).toEqual([]);

  // A confirm triple-click settles once: exactly one DELETE.
  await row(page, 1).locator('button.btn-danger').click();
  await accept(page).evaluate(button => { button.click(); button.click(); button.click(); });
  await expect.poll(() => fixture.snapshot().requests.singleDelete).toEqual([1]);
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
});

test('WS2-P1 Escape and Tab stay owned by the dialog even after focus leaves it, and nested dialogs never clear each other\'s body state', async ({ page }) => {
  await isolateExternalFonts(page);
  await installDownloadsFixture(page, [transfer(1, 'Alpha')]);
  await page.goto('/');
  await openDownloads(page);

  await row(page, 1).locator('button.btn-danger').click();
  const overlay = page.locator('.dp-modal-overlay');
  await expect(overlay).toBeVisible();

  // Focus escapes to <body> (backdrop click): Tab is pulled back into the dialog, and Escape still settles it.
  await overlay.click({position: {x: 4, y: 4}});
  expect(await page.evaluate(() => document.activeElement === document.body)).toBe(true);
  await page.keyboard.press('Tab');
  expect(await page.evaluate(() => !!document.activeElement.closest('.dp-modal-dialog'))).toBe(true);
  await page.keyboard.press('Shift+Tab');
  expect(await page.evaluate(() => !!document.activeElement.closest('.dp-modal-dialog'))).toBe(true);

  // A second dialog opened from inside the first: closing the top one keeps the body lock for the one beneath.
  const nested = await page.evaluate(() => {
    window.__nestedResult = 'pending';
    window.DPSettingsModal.confirm({title: 'Nested', message: 'Nested dialog', tone: 'warning'})
      .then(value => { window.__nestedResult = value; });
    return document.querySelectorAll('.dp-modal-overlay').length;
  });
  expect(nested).toBe(2);
  await page.keyboard.press('Escape');
  await expect.poll(() => page.evaluate(() => window.__nestedResult)).toBe(false);
  await expect(overlay).toHaveCount(1);
  expect(await page.evaluate(() => document.body.classList.contains('dp-modal-open'))).toBe(true);

  await page.keyboard.press('Escape');
  await expect(overlay).toHaveCount(0);
  expect(await page.evaluate(() => document.body.classList.contains('dp-modal-open'))).toBe(false);
});

test('WS2-P1 Settings destructive confirmation: Cancel restores the initiator, a failed operation keeps it focused, an accepted one lands on a surviving control', async ({ page }) => {
  await isolateExternalFonts(page);
  let failClear = false;
  const clears = [];
  let stored = true;
  let current = {};
  await page.route('**/api/auth/config', async route => {
    if (route.request().method() === 'GET') {
      const response = await route.fetch();
      current = {...await response.json(), oidc_client_secret_configured: stored};
      return route.fulfill({response, json: current});
    }
    if (route.request().method() !== 'PUT' || !route.request().postDataJSON()?.clear_oidc_client_secret) {
      return route.fallback();
    }
    clears.push(failClear ? 'failed' : 'cleared');
    if (failClear) {
      return route.fulfill({status: 500, contentType: 'application/json', body: JSON.stringify({detail: 'fixture clear failure'})});
    }
    stored = false;
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({...current, oidc_client_secret_configured: false})});
  });
  await page.goto('/');
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await expect(page.locator('#view-settings')).toHaveClass(/\bactive\b/);
  await motionSettled(page, '#content');
  await page.locator('.dp-settings-tabs .stab[data-tab="authentication"]').click();
  await settingsAtRest(page);
  const clear = page.locator('button[data-action="clear-oidc-secret"]');
  await expect(clear).toBeEnabled();

  await clear.click();
  await expect(page.locator('.dp-modal-overlay')).toBeVisible();
  await expect(page.locator('.dp-modal-dialog')).toHaveAttribute('role', 'alertdialog');
  await cancel(page).click();
  await expect(clear).toBeFocused();
  expect(clears).toEqual([]);

  failClear = true;
  await clear.click();
  await accept(page).click();
  await expect.poll(() => clears).toEqual(['failed']);
  await expect(clear).toBeEnabled();
  await expect(clear).toBeFocused();

  failClear = false;
  await clear.click();
  await accept(page).click();
  await expect.poll(() => clears).toEqual(['failed', 'cleared']);
  await expect(clear).toBeDisabled();
  await expect(page.locator('#dp-settings-field-oidc-client-secret')).toBeFocused();
});
