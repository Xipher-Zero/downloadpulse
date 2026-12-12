const { test, expect } = require('@playwright/test');

// Torrent/Magnet File-Selection Lifecycle Correction §6 / §24 — the built-in
// browser is an interactive client and MUST explicitly opt every torrent/magnet
// submission into the interactive file-selection lifecycle
// (selection_mode=interactive). Direct-link submission declares the same
// interactive intent (DP 1.0.13): intent never forces a picker -- the server
// offers one only for an actionable multi-file manifest. The server never
// infers interactive intent from an SSE connection, a session, a user agent,
// or the source string.

async function stubShell(page, capture) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));

  await page.route(url => url.pathname === '/api/torrents/add-magnet', route => {
    capture.addMagnet.push(route.request().postDataJSON());
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({id: 11, name: 'magnet', status: 'pending'})});
  });
  await page.route(url => url.pathname === '/api/torrents/add-file', route => {
    capture.addFile.push(route.request().postData() || '');
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({id: 12, name: 'file', status: 'pending'})});
  });
  await page.route(url => url.pathname === '/api/links/add', route => {
    capture.linksAdd.push(route.request().postDataJSON());
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({id: 13, name: 'links', status: 'pending', items: [], accepted: 1})});
  });
}

function newCapture() {
  return {addMagnet: [], addFile: [], linksAdd: []};
}

test('manual magnet submission sends selection_mode=interactive', async ({page}) => {
  const capture = newCapture();
  await stubShell(page, capture);
  await page.goto('/');
  await page.waitForFunction(() => typeof window.addDashboardEntries === 'function');

  await page.fill('#q-transfer-input', 'magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa');
  await page.click('#btn-add-transfer');

  await expect.poll(() => capture.addMagnet.length).toBe(1);
  expect(capture.addMagnet[0].selection_mode).toBe('interactive');
  expect(capture.linksAdd).toEqual([]);
});

test('bulk magnet submission sends selection_mode=interactive on every entry', async ({page}) => {
  const capture = newCapture();
  await stubShell(page, capture);
  await page.goto('/');
  await page.waitForFunction(() => typeof window.addDashboardEntries === 'function');

  const magnets = [
    'magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    'magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc',
  ];
  await page.fill('#q-transfer-input', magnets.join('\n'));
  await page.click('#btn-add-transfer');

  await expect.poll(() => capture.addMagnet.length).toBe(2);
  for (const body of capture.addMagnet) {
    expect(body.selection_mode).toBe('interactive');
  }
});

test('torrent file upload appends selection_mode=interactive to the multipart form', async ({page}) => {
  const capture = newCapture();
  await stubShell(page, capture);
  await page.goto('/');
  await page.waitForSelector('#torrent-file-input', {state: 'attached'});

  await page.setInputFiles('#torrent-file-input', {
    name: 'example.torrent',
    mimeType: 'application/x-bittorrent',
    buffer: Buffer.from('d8:announce4:test4:infod4:name4:test6:lengthi1eee'),
  });

  await expect.poll(() => capture.addFile.length).toBe(1);
  expect(capture.addFile[0]).toContain('name="selection_mode"');
  expect(capture.addFile[0]).toContain('interactive');
});

test('direct-link submission sends selection_mode=interactive', async ({page}) => {
  const capture = newCapture();
  await stubShell(page, capture);
  await page.goto('/');
  await page.waitForFunction(() => typeof window.addDashboardEntries === 'function');

  await page.fill('#q-transfer-input', 'https://example-hoster.test/file/abcdef');
  await page.click('#btn-add-transfer');

  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0].selection_mode).toBe('interactive');
  expect(capture.addMagnet).toEqual([]);
});

// Tyler second pass, WS3: one submission's intent is asked once, before
// anything is admitted (chooseSubmissionIntent, /links/intent). A link that
// opens one video inside its playlist asks Single video (the default) or
// Entire playlist; a submission of more than one item, or one that acquires a
// playlist, asks Grouped transfer (the default) or Individual transfers --
// revealed in place when a scope choice makes it apply. One dialog, one final
// Add Downloads. The mocked server answers exactly as the backend does.
const VIDEO = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ';
const MIX_ONE = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&index=12';
const MIX_TWO = 'https://music.youtube.com/watch?v=aaaaaaaaaaa&list=RDAMVMaaaaaaaaaaa';
const PLAYLIST = 'https://www.youtube.com/playlist?list=PLbpi6ZahtOH6Ar_3GPy3workQZiTQKzxs';
const CHOICES = [{scope: 'item', label: 'Current Video'}, {scope: 'collection', label: 'Playlist'}];
const FILE_A = 'https://files.example.test/a.bin';
const FILE_B = 'https://files.example.test/b.bin';
const SHOTS = process.env.DP_SHOTS || '';

const asksScope = cell => /[?&]v=/.test(cell) && /[?&]list=/.test(cell);
const isPlaylist = cell => /\/playlist\?list=/.test(cell);

async function stubScopeAdmission(page, capture, {failMembers = [], uncertainMembers = [], unattempted = []} = {}) {
  await stubShell(page, capture);
  capture.intents = [];
  await page.route(url => url.pathname === '/api/links/intent', route => {
    const body = route.request().postDataJSON();
    capture.intents.push(body);
    const rows = body.links;
    const cells = rows.flatMap(link => link.split('\t'));
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
      members: rows.length, groupings: ['grouped', 'individual'],
      links: cells.map((cell, index) => ({cell, index})).filter(({cell}) => asksScope(cell))
        .map(({index}) => ({index, choices: CHOICES})),
      collections: cells.map((cell, index) => ({cell, index})).filter(({cell}) => isPlaylist(cell)).map(({index}) => index)})});
  });
  await page.unroute(url => url.pathname === '/api/links/add').catch(() => {});
  await page.route(url => url.pathname === '/api/links/add', route => {
    const body = route.request().postDataJSON();
    capture.linksAdd.push(body);
    const cells = body.links.flatMap(link => link.split('\t'));
    const answers = body.acquisition_scopes || {};
    const missing = cells.map((cell, index) => ({cell, index}))
      .filter(({cell}) => asksScope(cell) && !answers[cell]).map(({index}) => ({index, choices: CHOICES}));
    if (missing.length) {
      return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {
        confirmation: 'acquisition_scope', links: missing,
        message: 'Choose whether to download the linked item or its collection.'}})});
    }
    if (body.grouping === 'individual' && body.links.length > 1) {
      // The server's answer for each member (ApplicationService._submit_members).
      const others = [...failMembers, ...uncertainMembers, ...unattempted];
      const accepted = body.links.map((_link, index) => index + 1).filter(number => !others.includes(number));
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
        ok: true, id: 13, items: accepted.map(number => ({id: 100 + number, status: 'pending'})), accepted: accepted.length,
        grouping: 'individual', accepted_members: accepted,
        failed: failMembers.map(member => ({member, code: 'submit.member_refused'})),
        ...(uncertainMembers.length ? {uncertain_members: uncertainMembers} : {}),
        ...(unattempted.length ? {not_attempted_members: unattempted} : {})})});
    }
    return route.fulfill({status: 200, contentType: 'application/json',
      body: JSON.stringify({id: 13, name: 'links', status: 'pending', items: [], accepted: cells.length})});
  });
}

async function bootQuickAdd(page) {
  await page.goto('/');
  await page.waitForFunction(() => typeof window.addDashboardEntries === 'function' && window.DPSettingsModal);
}

const dialogOf = page => page.locator('.dp-modal-overlay [role="dialog"]');
const radio = (dialog, name) => dialog.getByRole('radio', {name: new RegExp(`^${name}`)});

/** Every choice unit: its radio vertically centred on its title-and-hint block,
 * the title and hint on one start edge, every radio on one column. */
async function choiceGeometry(page) {
  return page.evaluate(() => [...document.querySelectorAll('.dp-intent-choice')].filter(unit => unit.offsetParent)
    .map(unit => {
      const r = unit.querySelector('input').getBoundingClientRect();
      const text = unit.querySelector('.dp-intent-choice-text').getBoundingClientRect();
      const title = unit.querySelector('.dp-intent-choice-title').getBoundingClientRect();
      const hint = unit.querySelector('.dp-intent-choice-hint').getBoundingClientRect();
      const rtl = getComputedStyle(unit).direction === 'rtl';
      return {centre: Math.abs((r.top + r.height / 2) - (text.top + text.height / 2)),
        edge: rtl ? Math.abs(title.right - hint.right) : Math.abs(title.left - hint.left),
        radioX: rtl ? r.right : r.left};
    }));
}

/** Every running animation finished (the dialog's entrance, a disclosure): resolves to nothing. */
async function settled(page) {
  await page.evaluate(() => Promise.all(document.getAnimations().map(animation => animation.finished.catch(() => null))));
}

async function expectShapes(page, count) {
  const units = await choiceGeometry(page);
  expect(units).toHaveLength(count);
  for (const unit of units) {
    expect(unit.centre).toBeLessThanOrEqual(1);
    expect(unit.edge).toBeLessThanOrEqual(0.5);
    expect(Math.abs(unit.radioX - units[0].radioX)).toBeLessThanOrEqual(0.5);
  }
}

test('one ordinary link is submitted at once, with no dialog and no intent it did not ask for', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', VIDEO);
  await page.click('#btn-add-transfer');
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0].links).toEqual([VIDEO]);
  expect(capture.linksAdd[0].acquisition_scopes).toBeUndefined();
  expect(capture.linksAdd[0].grouping).toBeUndefined();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
});

test('a video inside its playlist: Single video by default; Entire playlist reveals the grouping in place', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', MIX_ONE);
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await expect(dialog.locator('.dp-modal-title')).toHaveText('Choose How to Add');
  await expect(dialog.getByText('This link opens a video that is part of a playlist.')).toBeVisible();
  await expect(dialog.locator('.dp-modal-code')).toHaveText(MIX_ONE);
  await expect(radio(dialog, 'Single video')).toBeChecked();
  const grouping = dialog.locator('.dp-intent-section').last();
  await expect(grouping).toBeHidden();
  await expect(dialog.locator('[data-modal-accept]')).toHaveText('Add Downloads');
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-scope-default.png`});
  // The whole unit is the choice: its hint line chooses it.
  await dialog.getByText('Choose from the videos in its playlist.').click();
  await expect(radio(dialog, 'Entire playlist')).toBeChecked();
  await expect(grouping).toBeVisible();
  await expect(grouping.getByText("Choose how to download the playlist's videos.")).toBeVisible();
  await expect(grouping.getByText('Create a separate transfer for each video.')).toBeVisible();   // video-only wording
  await expect(radio(dialog, 'Grouped transfer')).toBeChecked();
  await expectShapes(page, 4);
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-scope-playlist-grouping.png`});
  await radio(dialog, 'Single video').check();
  await expect(grouping).toBeHidden();                                           // put away again
  await radio(dialog, 'Entire playlist').check();
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0]).toMatchObject({links: [MIX_ONE], selection_mode: 'interactive',
    acquisition_scopes: {[MIX_ONE]: 'collection'}, grouping: 'grouped'});
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  await expect(page.locator('#q-transfer-input')).toHaveValue('');
});

test('a mixed submission: every scope selector, then one grouping selector, in one dialog', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', [FILE_A, MIX_ONE, FILE_B, MIX_TWO, PLAYLIST].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(1);              // never stacked
  await expect(dialog.locator('.dp-modal-code')).toHaveText([MIX_ONE, MIX_TWO, PLAYLIST]);
  await expect(dialog.getByRole('radiogroup')).toHaveCount(3);
  await expect(dialog.getByText('You are adding 5 items.')).toBeVisible();
  await expect(dialog.getByText('Create a separate transfer for each item.')).toBeVisible();
  // The grouping selector follows every scope selector.
  const order = await dialog.getByRole('radiogroup').evaluateAll(groups => groups.map(group => group.getAttribute('aria-label')));
  expect(order).toEqual(['What to download', 'What to download', 'How to group']);
  await radio(dialog, 'Entire playlist').nth(1).check();
  await expectShapes(page, 6);
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-mixed.png`});
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0].links).toEqual([FILE_A, MIX_ONE, FILE_B, MIX_TWO, PLAYLIST]);
  expect(capture.linksAdd[0].acquisition_scopes).toEqual({[MIX_ONE]: 'item', [MIX_TWO]: 'collection'});   // no batch default
  expect(capture.linksAdd[0].grouping).toBe('grouped');
  expect(capture.intents).toHaveLength(1);
});

test('Individual transfers: a refused member stays in Quick Add; a playlist is added with the intent recorded', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture, {failMembers: [2]});
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', [FILE_A, FILE_B].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await expect(dialog.getByText('You are adding 2 items.')).toBeVisible();
  await expect(radio(dialog, 'Grouped transfer')).toBeChecked();
  await expectShapes(page, 2);
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-grouping-default.png`});
  await radio(dialog, 'Individual transfers').check();
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0]).toMatchObject({links: [FILE_A, FILE_B], grouping: 'individual'});
  await expect(page.locator('#q-transfer-input')).toHaveValue(FILE_B);
  await expect(page.locator('.toast').last()).toContainText('1 handled');

  // A playlist with Individual transfers is added: its videos are chosen next, each its own transfer.
  await page.fill('#q-transfer-input', PLAYLIST);
  await page.click('#btn-add-transfer');
  await expect(dialog.getByText('This link is a playlist.')).toBeVisible();
  await radio(dialog, 'Individual transfers').check();
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(2);
  expect(capture.linksAdd[1]).toMatchObject({links: [PLAYLIST], grouping: 'individual', selection_mode: 'interactive'});
  await expect(page.locator('#q-transfer-input')).toHaveValue('');
  await expect(page.locator('.toast.error')).toHaveCount(0);
});

test('Individual transfers: a member that may have been added, and one never attempted, stay with their own words', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture, {uncertainMembers: [2], unattempted: [3]});
  await bootQuickAdd(page);
  const FILE_C = 'https://files.example.test/c.bin';
  await page.fill('#q-transfer-input', [FILE_A, FILE_B, FILE_C].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await radio(dialog, 'Individual transfers').check();
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  // Only the admitted member leaves Quick Add; neither of the others is called refused or added.
  await expect(page.locator('#q-transfer-input')).toHaveValue([FILE_B, FILE_C].join('\n'));
  const toasts = page.locator('.toast');
  await expect(toasts.filter({hasText: '1 handled'})).toHaveCount(1);
  // Said on its own whatever else is said: adding it again unchecked could add it twice.
  await expect(toasts.filter({hasText: 'This item may already have been added. Check Downloads before adding it again.'}))
    .toHaveCount(1);
  expect(await page.evaluate(() => window.DPI18n.t('quick_add.member_not_attempted'))).toBe('This item was not added. Add it again.');
});

test('Cancel and X add nothing and keep every line; the dialog is blocking; Ctrl+Enter never adds twice', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await bootQuickAdd(page);
  const magnet = 'magnet:?xt=urn:btih:' + 'a'.repeat(40);
  const text = [FILE_A, MIX_ONE, magnet].join('\n');
  await page.fill('#q-transfer-input', text);
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await expect(dialog).toBeVisible();
  await expect(dialog).toHaveAttribute('aria-modal', 'true');
  await expect(dialog).toHaveAttribute('aria-labelledby', /.+/);
  // Ctrl+Enter in Quick Add while the dialog is open adds nothing more.
  await page.evaluate(() => window.addDashboardEntries());
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(1);
  expect(capture.intents).toHaveLength(1);
  // Blocking: the backdrop and Escape decide nothing.
  await page.mouse.click(4, 4);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeVisible();
  await dialog.locator('[data-modal-cancel]').click();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  await expect(page.locator('#q-transfer-input')).toHaveValue(text);
  expect(capture.linksAdd).toEqual([]);
  expect(capture.addMagnet).toEqual([]);
  await page.click('#btn-add-transfer');
  await dialog.locator('[data-modal-close]').click();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  await expect(page.locator('#q-transfer-input')).toHaveValue(text);
  expect(capture.linksAdd).toEqual([]);
});

test('the intent dialog is keyboard-complete: focus starts inside, stays inside, arrows choose', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', [MIX_ONE, FILE_A].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await expect(dialog).toBeVisible();
  const inside = () => page.evaluate(() => Boolean(document.activeElement && document.activeElement.closest('.dp-modal-dialog')));
  expect(await inside()).toBe(true);
  const seen = [];
  for (let step = 0; step < 6; step += 1) {
    await page.keyboard.press('Tab');
    expect(await inside()).toBe(true);
    seen.push(await page.evaluate(() => document.activeElement.type === 'radio'
      ? `radio:${document.activeElement.closest('label').querySelector('.dp-intent-choice-title').textContent}`
      : (document.activeElement.getAttribute('aria-label') || document.activeElement.textContent.trim())));
  }
  expect(seen).toEqual(expect.arrayContaining(['radio:Single video', 'radio:Grouped transfer', 'Cancel', 'Add Downloads']));
  await radio(dialog, 'Single video').focus();
  await page.keyboard.press('ArrowDown');
  await expect(radio(dialog, 'Entire playlist')).toBeChecked();
  await dialog.locator('[data-modal-accept]').focus();
  await page.keyboard.press('Enter');
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0].acquisition_scopes).toEqual({[MIX_ONE]: 'collection'});
});

for (const width of [1440, 390, 320]) {
  test(`the intent dialog's layout at ${width}px: centred, each choice one unit, nothing overflows`, async ({page}) => {
    const capture = newCapture();
    await stubScopeAdmission(page, capture);
    await page.setViewportSize({width, height: 900});
    await bootQuickAdd(page);
    await page.fill('#q-transfer-input', [MIX_ONE, FILE_A].join('\n'));
    await page.click('#btn-add-transfer');
    const dialog = dialogOf(page);
    await expect(dialog).toBeVisible();
    const frame = await dialog.boundingBox();
    const centre = frame.x + frame.width / 2;
    const title = dialog.locator('.dp-modal-title');
    const titleText = await title.evaluate(node => {
      const range = document.createRange();
      range.selectNodeContents(node);
      const box = range.getBoundingClientRect();
      return {x: box.x, width: box.width};
    });
    expect(Math.abs((titleText.x + titleText.width / 2) - centre)).toBeLessThanOrEqual(1.5);   // centred heading
    for (const node of [dialog.locator('.dp-modal-message--center').first(), dialog.locator('.dp-intent-choices').first(),
      dialog.locator('.dp-intent-choices').last()]) {
      const box = await node.boundingBox();
      expect(Math.abs((box.x + box.width / 2) - centre)).toBeLessThanOrEqual(1.5);
    }
    await expect(dialog.locator('.dp-modal-message--center').first()).toHaveCSS('text-align', 'center');
    await expectShapes(page, 4);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-layout-${width}.png`});
  });
}

test('en-XA, right to left and a live language change: every word re-said in place, the choices keep their shape', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  await page.setViewportSize({width: 390, height: 900});
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', [MIX_ONE, FILE_A].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = dialogOf(page);
  await radio(dialog, 'Entire playlist').check();
  await page.evaluate(() => window.DPI18n.setLocale('en-XA'));
  await expect(dialog.locator('.dp-modal-title')).toContainText('⟦');
  for (const text of await dialog.locator('.dp-intent-choice-title, .dp-intent-choice-hint, .dp-modal-message--center:not(.dp-modal-code), [data-modal-accept], [data-modal-cancel]').allTextContents()) {
    expect(text).toContain('⟦');
  }
  await expect(radio(dialog, '⟦')).toHaveCount(4);
  await expectShapes(page, 4);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-en-XA-390.png`});
  await page.evaluate(() => window.DPI18n.setLocale('ar', {catalog: '/i18n/ar.js', dir: 'rtl'}));
  await expect(dialog.locator('.dp-modal-title')).toHaveText('اختيار طريقة الإضافة');
  await expect(dialog.locator('.dp-modal-code').first()).toHaveCSS('direction', 'ltr');
  await expectShapes(page, 4);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  if (SHOTS) await settled(page) || await page.screenshot({path: `${SHOTS}/app-ar-rtl-390.png`});
  // The choices made before the change are still the choices.
  await expect(dialog.locator('input[value="collection"]')).toBeChecked();
  await page.evaluate(() => window.DPI18n.setLocale('en'));
  await expect(dialog.locator('.dp-modal-title')).toHaveText('Choose How to Add');
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0]).toMatchObject({acquisition_scopes: {[MIX_ONE]: 'collection'}, grouping: 'grouped'});
});

test('a link file with a video inside its playlist is declined, never guessed', async ({page}) => {
  const capture = newCapture();
  await stubShell(page, capture);
  let uploads = 0;
  await page.route(url => url.pathname === '/api/links/add-file', route => {
    uploads += 1;
    return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {
      confirmation: 'acquisition_scope', links: [{index: 0, choices: CHOICES}],
      message: 'Choose whether to download the linked item or its collection.'}})});
  });
  await page.goto('/');
  await page.waitForSelector('#torrent-file-input', {state: 'attached'});
  await page.setInputFiles('#torrent-file-input', {name: 'links.txt', mimeType: 'text/plain',
    buffer: Buffer.from(MIX_ONE + '\n')});
  await expect(page.locator('.toast')).toContainText('Quick Add');
  expect(uploads).toBe(1);
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
});

test('in one paste, two chosen playlists are each their own collection selector; cancelling one cancels only it', async ({page}) => {
  const capture = newCapture();
  await stubScopeAdmission(page, capture);
  const MIX_THREE = 'https://www.youtube.com/watch?v=ccccccccccc&list=PLccccccccccc';
  const members = [1, 2].map(n => ({entry_id: `m-${n}`, name: `Song ${n}.webm`, relative_path: `Song ${n}.webm`, size_bytes: 0}));
  const cancelled = [];
  const confirmed = {};
  for (const id of [21, 22]) {
    await page.route(url => url.pathname === `/api/torrents/${id}/file-selection`, route =>
      route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
        eligible: true, mutable: true, manifest_id: `manifest-${id}`, decision: 'pending', file_count: 2,
        entries: members, selected_entry_ids: [], auto_offer: true, decision_deadline: null, server_now: 1,
        explicit_only: true, file_selection_affordance: 'choose'})}));
    await page.route(url => url.pathname === `/api/torrents/${id}`, route =>
      route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({id, name: `collection ${id}`})}));
    await page.route(url => url.pathname === `/api/torrents/${id}/cancel`, route => {
      cancelled.push(id);
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({ok: true})});
    });
    await page.route(url => url.pathname === `/api/torrents/${id}/file-selection/confirm`, route => {
      confirmed[id] = route.request().postDataJSON();
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({ok: true})});
    });
  }
  await bootQuickAdd(page);
  await page.fill('#q-transfer-input', [MIX_TWO, MIX_THREE].join('\n'));
  await page.click('#btn-add-transfer');
  const dialog = page.locator('.dp-modal-overlay [role="dialog"]');
  await expect(dialog.locator('.dp-modal-code')).toHaveText([MIX_TWO, MIX_THREE]);
  for (const index of [0, 1]) await dialog.getByRole('radio', {name: /^Entire playlist/}).nth(index).check();
  await dialog.locator('[data-modal-accept]').click();
  await expect.poll(() => capture.linksAdd.length).toBe(1);
  expect(capture.linksAdd[0].links).toEqual([MIX_TWO, MIX_THREE]);
  expect(capture.linksAdd[0].acquisition_scopes).toEqual({[MIX_TWO]: 'collection', [MIX_THREE]: 'collection'});
  await expect(page.locator('#q-transfer-input')).toHaveValue('');

  // Two collections offered for selection (21, 22) after one submission. Cancelling
  // 21 from its selector cancels 21 alone; 22 is still offered and decidable.
  const offer = id => page.evaluate(transferId => document.dispatchEvent(new CustomEvent(
    'downloadpulse:file-selection-available', {detail: {transfer_id: transferId}})), id);
  await offer(21);
  await expect(page.locator('#modal[data-dp-modal-mode="file-selection"]')).toBeVisible();
  await page.locator('#modal-footer .dp-fs-cancel').click();
  await expect.poll(() => cancelled).toEqual([21]);
  await offer(22);
  await expect(page.locator('#modal[data-dp-modal-mode="file-selection"]')).toBeVisible();
  await expect(page.locator('.dp-fs-subtitle')).toHaveText('collection 22');
  await page.locator('#modal-footer .dp-fs-confirm').click();
  await expect.poll(() => confirmed[22]).toEqual({manifest_id: 'manifest-22', entry_ids: ['m-1', 'm-2']});
  expect(cancelled).toEqual([21]);
});
