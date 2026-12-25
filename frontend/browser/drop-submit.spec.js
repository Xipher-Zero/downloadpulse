const { test, expect } = require('@playwright/test');
const { pauseClockBeforeBoot } = require('./page-clock');
const { showLocale } = require('./locale-ready');

// DND-01: dropping files or links anywhere on the window (ui-drop-submit.js)
// submits through the one transfer-file owner (app.js uploadTransferFile), as
// the picker does. Drops are synthetic DataTransfer events; every submission
// route is mocked, so nothing is added to the server.

const META4 = '<?xml version="1.0" encoding="UTF-8"?><metalink xmlns="urn:ietf:params:xml:ns:metalink"><file name="a.iso"><url>https://dp-drop.example/a.iso</url></file></metalink>';
const METALINK3 = '<?xml version="1.0" encoding="UTF-8"?><metalink version="3.0" xmlns="http://www.metalinker.org/"><files><file name="a.iso"><resources><url type="http">https://dp-drop.example/a.iso</url></resources></file></files></metalink>';

const json = (route, status, body) => route.fulfill({status, contentType: 'application/json', body: JSON.stringify(body)});
const named = body => (/filename="([^"]+)"/.exec(body || '') || [])[1];

async function isolate(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
}

// Every submission route, mocked; ``uploads`` records [path, file name] in order.
async function mockUploads(page, {fail = [], ids = {}} = {}) {
  const uploads = [];
  let next = 900;
  for (const path of ['/api/torrents/add-file', '/api/usenet/add-file', '/api/multimeta/add-file', '/api/links/add-file', '/api/links/add']) {
    await page.route(url => url.pathname === path, route => {
      const name = named(route.request().postData());
      uploads.push([path, name || null]);
      if (fail.includes(name)) return json(route, 502, {detail: 'The service refused this file'});
      const id = ids[name] || next++;
      return json(route, 200, {id, name, status: 'pending', ok: true, accepted: 1, items: [{id}]});
    });
  }
  return uploads;
}

async function boot(page) {
  await page.goto('/');
  await page.waitForFunction(() => Boolean(window.DPTransferFiles && window.DPModal && window.DPI18n));
}

// A DataTransfer as a drop from the system carries it.
function transfer(page, {files = [], uriList = '', text = ''} = {}) {
  return page.evaluateHandle(({files, uriList, text}) => {
    const data = new DataTransfer();
    for (const file of files) data.items.add(new File([file.body], file.name, {type: file.type || ''}));
    if (uriList) data.setData('text/uri-list', uriList);
    if (text) data.setData('text/plain', text);
    return data;
  }, {files, uriList, text});
}

// Dispatches a drag event at ``selector``; resolves whether its default was prevented.
function fire(page, selector, type, data) {
  return page.evaluate(({selector, type, data}) => {
    const target = document.querySelector(selector);
    const event = new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer: data});
    target.dispatchEvent(event);
    return {prevented: event.defaultPrevented};
  }, {selector, type, data});
}

// The drop effect a dragover sets: a constructed DataTransfer outside a real
// drag keeps no drop effect, so this dragover carries a plain one that does.
function dragoverEffect(page, selector, types) {
  return page.evaluate(({selector, types}) => {
    const event = new Event('dragover', {bubbles: true, cancelable: true});
    const data = {types, dropEffect: 'unset', items: [], files: [], getData: () => ''};
    Object.defineProperty(event, 'dataTransfer', {value: data});
    document.querySelector(selector).dispatchEvent(event);
    return {prevented: event.defaultPrevented, effect: data.dropEffect};
  }, {selector, types});
}

async function drop(page, selector, spec) {
  const data = await transfer(page, spec);
  await fire(page, selector, 'dragenter', data);
  await fire(page, selector, 'dragover', data);
  return fire(page, selector, 'drop', data);
}

const overlay = page => page.locator('#dp-drop-overlay');
const lastToast = page => page.locator('#toasts .toast').last();

// Every change of the overlay's data-state, with when it happened (performance.now()).
function watchState(page) {
  return page.evaluate(() => {
    const node = document.getElementById('dp-drop-overlay');
    window.__dropStates = [];
    window.__dropObserver?.disconnect();
    window.__dropObserver = new MutationObserver(() => window.__dropStates.push([performance.now(), node.dataset.state]));
    window.__dropObserver.observe(node, {attributes: true, attributeFilter: ['data-state']});
  });
}
const states = page => page.evaluate(() => window.__dropStates.map(([, state]) => state));

// A dragleave or dragenter at a point of the window (clientX/Y), as an engine says it.
function fireAt(page, selector, type, data, x, y) {
  return page.evaluate(({selector, type, data, x, y}) => {
    document.querySelector(selector).dispatchEvent(
      new DragEvent(type, {bubbles: true, cancelable: true, dataTransfer: data, clientX: x, clientY: y}));
  }, {selector, type, data, x, y});
}

// A session read the page started may still be in flight when a test ends:
// the routes are lifted without failing on it.
test.afterEach(async ({page}) => { await page.unrouteAll({behavior: 'ignoreErrors'}); });

test('files dragged in from outside show the overlay; it never takes the pointer', async ({page}) => {
  await isolate(page);
  await boot(page);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await expect(overlay(page)).toHaveAttribute('aria-hidden', 'true');
  await expect(overlay(page)).toBeHidden();

  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  await fire(page, '#content', 'dragenter', data);
  expect((await fire(page, '#content', 'dragover', data)).prevented).toBe(true);
  expect(await dragoverEffect(page, '#content', ['Files'])).toEqual({prevented: true, effect: 'copy'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await expect(overlay(page).locator('.dp-drop-title:visible')).toHaveText('Drop to add downloads');
  await expect(overlay(page).locator('.dp-drop-hint:visible')).toHaveText('Torrent, NZB, Metalink 4 or a list of links');
  await expect(overlay(page).locator('img[src="/icons/dp/card-download.svg"]')).toBeVisible();
  const style = await overlay(page).evaluate(node => {
    const s = getComputedStyle(node), before = getComputedStyle(node, '::before');
    return {pointer: s.pointerEvents, z: Number(s.zIndex), blur: s.backdropFilter, border: before.borderTopStyle,
            inset: before.top, modal: Number(getComputedStyle(document.getElementById('overlay')).zIndex)};
  });
  expect(style).toMatchObject({pointer: 'none', blur: expect.stringContaining('blur(8px)'), border: 'dashed', inset: '12px'});
  expect(style.z).toBeLessThan(style.modal);

  // Enter, leave: the count returns to zero and it hides at once. Links show it too.
  const links = await transfer(page, {uriList: 'https://dp-drop.example/x.bin'});
  await fire(page, '#content', 'dragleave', data);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await fire(page, '#content', 'dragenter', links);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  // Escape resets it too.
  await page.keyboard.press('Escape');
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
});

// V1 (1.0.12): no presentation timeout. data-state does not change once while
// one drag lasts -- however long it rests, wherever it moves, over the overlay
// itself too -- and changes once, to hidden, when the drag leaves the window.
test('the overlay stays, unchanged, for the whole of one drag and leaves only when the drag does', async ({page}) => {
  test.setTimeout(30_000);
  await isolate(page);
  await boot(page);
  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  await watchState(page);
  await fireAt(page, '#content', 'dragenter', data, 600, 400);
  await fire(page, '#content', 'dragover', data);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');

  // At rest: no event at all for 2 s, then 5 s.
  await page.waitForTimeout(2000);
  expect(await states(page)).toEqual(['accept']);
  await fire(page, '#content', 'dragover', data);
  await page.waitForTimeout(5000);
  expect(await states(page)).toEqual(['accept']);

  // Moving: from element to element (enter the next, then leave the last, as engines order it),
  // over the overlay itself, and onto an element whose leave is never said (it is replaced as the
  // page redraws) -- all inside the window.
  const path = ['#sidebar', '#dp-drop-overlay', '.dp-drop-card', '#dp-drop-overlay', '#content', '#sidebar'];
  let last = '#content';
  for (const selector of path) {
    await fireAt(page, selector, 'dragenter', data, 300, 300);
    await fire(page, selector, 'dragover', data);
    await fireAt(page, last, 'dragleave', data, 300, 300);
    last = selector;
  }
  await fireAt(page, '#content', 'dragenter', data, 500, 500);     // its leave is lost: counted one too many
  await page.waitForTimeout(300);
  expect(await states(page)).toEqual(['accept']);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');

  // Out of the window -- the count still one too many: hidden, once.
  await fireAt(page, '#sidebar', 'dragleave', data, -1, 300);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  expect(await states(page)).toEqual(['accept', 'hidden']);

  // A drag whose end the page never heard (cancelled outside the window): the next mouse move ends it.
  await fireAt(page, '#content', 'dragenter', data, 600, 400);
  await fireAt(page, '#content', 'dragenter', data, 600, 400);     // over-counted: a leave was lost
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await page.mouse.move(700, 450);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
});

// The desktop window on Linux and macOS (1.0.12): its shell captures a drag from another
// application and tells the page its course by fixed scripts (dp-native-drag); the overlay
// follows it as it follows the page's own drag -- the same states, no timer.
const native = (page, detail) => page.evaluate(d => window.dispatchEvent(new CustomEvent('dp-native-drag', {detail: d})), detail);

test('a drag the desktop shell captured shows the same overlay, unchanged until it leaves or drops', async ({page}) => {
  test.setTimeout(30_000);
  await isolate(page);
  await boot(page);
  await watchState(page);
  await native(page, {phase: 'enter', kind: 'files'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  // At rest, nothing said for 2 s, then 5 s: no timer hides it.
  await page.waitForTimeout(2000);
  expect(await states(page)).toEqual(['accept']);
  await page.waitForTimeout(5000);
  expect(await states(page)).toEqual(['accept']);
  // Out of the window: hidden, once.
  await native(page, {phase: 'leave'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  expect(await states(page)).toEqual(['accept', 'hidden']);
  // Back in with a link, then dropped: hidden, as a drop on the page hides it.
  await native(page, {phase: 'enter', kind: 'link'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await native(page, {phase: 'drop'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  expect(await states(page)).toEqual(['accept', 'hidden', 'accept', 'hidden']);
  await expect(page.locator('#toasts .toast')).toHaveCount(0);   // the drop's words come with its files
  // Escape ends it too.
  await native(page, {phase: 'enter', kind: 'files'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await page.keyboard.press('Escape');
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
});

test('while a shell drag lasts, a mouse move, a blur or the engine\'s own drag events never end its overlay', async ({page}) => {
  test.setTimeout(30_000);
  await isolate(page);
  await boot(page);
  await watchState(page);
  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  await native(page, {phase: 'enter', kind: 'files'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  // Held: everything an engine may say meanwhile (WebKit, told nothing of the drag).
  await page.mouse.move(600, 400);
  await page.mouse.move(650, 420);
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await fireAt(page, '#content', 'dragleave', data, -1, 300);
  await fireAt(page, '#content', 'dragleave', data, 300, 300);
  await page.evaluate(() => window.dispatchEvent(new DragEvent('dragend', {bubbles: true})));
  await fireAt(page, '#content', 'dragenter', await transfer(page, {text: 'hello'}), 300, 300);
  await page.waitForTimeout(1500);
  expect(await states(page)).toEqual(['accept']);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  // The shell's leave ends it; the next drag ends on its drop; a third on Escape.
  await native(page, {phase: 'leave'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await native(page, {phase: 'enter', kind: 'link'});
  await page.mouse.move(610, 410);
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  await native(page, {phase: 'drop'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await native(page, {phase: 'enter', kind: 'files'});
  await page.keyboard.press('Escape');
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  expect(await states(page)).toEqual(['accept', 'hidden', 'accept', 'hidden', 'accept', 'hidden']);
  // Once the shell's drag is over, the page's own rules are back: a mouse move ends a drag it never heard end.
  await fireAt(page, '#content', 'dragenter', data, 600, 400);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await page.mouse.move(700, 450);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
});

test('a shell drag carrying neither files nor links, or one while a dialog is open, shows nothing', async ({page}) => {
  await isolate(page);
  await boot(page);
  await watchState(page);
  await native(page, {phase: 'enter', kind: 'other'});
  await native(page, {phase: 'enter'});
  await native(page, 'enter');
  await page.evaluate(() => window.DPModal.open({mode: 'details', title: 'x'}));
  await native(page, {phase: 'enter', kind: 'files'});
  await page.waitForTimeout(300);
  expect(await states(page)).toEqual([]);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
});

test('a drag that starts in the page, plain text, or a drag while a dialog is open shows nothing', async ({page}) => {
  await isolate(page);
  await boot(page);
  const files = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  // A drag started in this document.
  await page.evaluate(() => document.querySelector('#sidebar').dispatchEvent(new DragEvent('dragstart', {bubbles: true})));
  await fire(page, '#content', 'dragenter', files);
  expect(await dragoverEffect(page, '#content', ['Files'])).toEqual({prevented: true, effect: 'none'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await page.evaluate(() => document.querySelector('#sidebar').dispatchEvent(new DragEvent('dragend', {bubbles: true})));
  // Plain text alone is not a drop the overlay offers.
  const text = await transfer(page, {text: 'hello'});
  await fire(page, '#content', 'dragenter', text);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  // A dialog is open: nothing appears, and a drop does nothing.
  const uploads = await mockUploads(page);
  await page.evaluate(() => window.DPModal.open({mode: 'details', title: 'x'}));
  await fire(page, '#content', 'dragenter', files);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  expect((await fire(page, '#content', 'drop', files)).prevented).toBe(true);
  // A drop that adds nothing says so (1.0.12), and why.
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing was added');
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText('Close the open dialog, then drop again.');
  expect(uploads).toEqual([]);
});

test('an account that cannot add downloads sees the denied overlay, and its drop submits nothing', async ({page}) => {
  await isolate(page);
  const readonly = authority => ({...authority, role: 'readonly',
    capabilities: ['interface', 'session', 'statistics.read', 'statistics.summary', 'transfers.read']});
  await page.route(url => url.pathname === '/app.js', async route => {
    const body = await (await route.fetch()).text();
    const marker = 'window.downloadPulseAuthority=Object.freeze(';
    const [head, rest] = body.split(marker);
    const end = rest.indexOf(');');
    return route.fulfill({status: 200, contentType: 'application/javascript',
      body: head + marker + JSON.stringify(readonly(JSON.parse(rest.slice(0, end)))) + rest.slice(end)});
  });
  await page.route('**/api/auth/session', async route => route.fulfill({status: 200, contentType: 'application/json',
    body: JSON.stringify(readonly(await (await route.fetch()).json()))}));
  const uploads = await mockUploads(page);
  await boot(page);
  await expect(page.locator('#torrent-file-input')).toHaveCount(0);   // no picker either

  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  await fire(page, '#content', 'dragenter', data);
  expect(await dragoverEffect(page, '#content', ['Files'])).toEqual({prevented: true, effect: 'none'});
  await expect(overlay(page)).toHaveAttribute('data-state', 'denied');
  await expect(overlay(page).locator('.dp-drop-title:visible')).toHaveText("Can't add here");
  await expect(overlay(page).locator('.dp-drop-hint:visible')).toHaveText("Your account can't add downloads");
  await expect(overlay(page).locator('img[src="/icons/dp/card-error.svg"]')).toBeVisible();
  await expect(overlay(page).locator('img[src="/icons/dp/card-download.svg"]')).toBeHidden();
  // The desktop shell's drag shows the same denied overlay.
  await fire(page, '#content', 'dragleave', data);
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('dp-native-drag', {detail: {phase: 'enter', kind: 'files'}})));
  await expect(overlay(page)).toHaveAttribute('data-state', 'denied');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('dp-native-drag', {detail: {phase: 'leave'}})));
  await expect(overlay(page)).toHaveAttribute('data-state', 'hidden');
  await fire(page, '#content', 'dragenter', data);
  expect((await fire(page, '#content', 'drop', data)).prevented).toBe(true);
  // It says so (1.0.12): a drop never ends in silence.
  await expect(page.locator('#toasts .toast')).toHaveCount(1);
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText("Can't add here");
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText("Your account can't add downloads");
  expect(uploads).toEqual([]);
});

test('a mixed drop: structured files submitted one after another, a link list into Quick Add, one summary toast', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page, {fail: ['b.nzb']});
  await boot(page);
  const result = await drop(page, '#content', {files: [
    {name: 'a.torrent', body: 'd4:infoe'},
    {name: 'b.nzb', body: '<nzb/>'},
    {name: 'c.meta4', body: META4},
    {name: 'links.txt', body: 'https://dp-drop.example/1.bin\n\nhttps://dp-drop.example/2.bin\n', type: 'text/plain'},
    {name: 'notes.pdf', body: '%PDF-1.4', type: 'application/pdf'},
    {name: 'empty.torrent', body: ''},
  ]});
  expect(result.prevented).toBe(true);
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Added 2 of 5');
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText(
    '2 unsupported (notes.pdf, empty.torrent), 1 not added 2 links added to Quick Add: review them, then press Add.');
  expect(uploads).toEqual([
    ['/api/torrents/add-file', 'a.torrent'], ['/api/usenet/add-file', 'b.nzb'], ['/api/multimeta/add-file', 'c.meta4']]);
  await expect(page.locator('#q-transfer-input')).toHaveValue('https://dp-drop.example/1.bin\nhttps://dp-drop.example/2.bin');
  await expect(page.locator('#toasts .toast')).toHaveCount(1);

  // Every file added: the plain count.
  await drop(page, '#content', {files: [{name: 'x.torrent', body: 'd4:infoe'}, {name: 'y.torrent', body: 'd4:infoe'}]});
  await expect(lastToast(page)).toHaveText('Added 2 downloads');
});

test('more than 50 files: the first 50 are taken, the rest said as skipped', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page);
  await boot(page);
  const files = Array.from({length: 52}, (_, i) => ({name: `f${i}.torrent`, body: 'd4:infoe'}));
  await drop(page, '#content', {files});
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Added 50 of 52', {timeout: 15000});
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText('2 skipped (more than 50 files)');
  expect(uploads.length).toBe(50);
});

test('a Metalink 3 .metalink is refused before upload; a Metalink 4 one goes to Multimeta, never as a link list', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page);
  await boot(page);
  await drop(page, '#content', {files: [{name: 'old.metalink', body: METALINK3}]});
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing added');
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText(
    'old.metalink is not a Metalink 4 file. Only Metalink 4 is supported.');
  expect(uploads).toEqual([]);

  await drop(page, '#content', {files: [{name: 'new.metalink', body: META4}]});
  await expect(lastToast(page)).toHaveText('Added 1 download');
  expect(uploads).toEqual([['/api/multimeta/add-file', 'new.meta4']]);

  // Only the start is read: a prefixed root after a comment and a doctype is
  // Metalink 4 however large the rest; a root that never starts there is not.
  const big = `<?xml version="1.0"?>\n<!-- made by a tool -->\n<!DOCTYPE metalink>\n<ml:metalink xmlns:ml="urn:ietf:params:xml:ns:metalink">${' '.repeat(70000)}<ml:file name="a"/></ml:metalink>`;
  await drop(page, '#content', {files: [{name: 'big.metalink', body: big}, {name: 'late.metalink', body: ' '.repeat(70000) + META4}]});
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Added 1 of 2');
  expect(uploads).toEqual([['/api/multimeta/add-file', 'new.meta4'], ['/api/multimeta/add-file', 'big.meta4']]);

  // The picker uses the same owner: one chosen Metalink 3 file says so alone.
  await page.locator('#torrent-file-input').setInputFiles({name: 'old.metalink', mimeType: 'application/metalink+xml', buffer: Buffer.from(METALINK3)});
  await expect(lastToast(page)).toHaveText('old.metalink is not a Metalink 4 file. Only Metalink 4 is supported.');
  expect(uploads.length).toBe(2);
});

test('links dropped on Downloads land in Quick Add on the Dashboard, focused, and nothing is submitted', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page);
  await boot(page);
  await page.locator('#sidebar .nav-item[data-view="torrents"]').click();
  await expect(page.locator('#view-torrents')).toHaveClass(/\bactive\b/);
  await page.locator('#q-transfer-input').evaluate(input => { input.value = 'https://dp-drop.example/kept.bin'; });

  await drop(page, '#content', {uriList: '# comment\nhttps://dp-drop.example/a.bin\r\nfile:///home/me/secret.txt\nmagnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'});
  await expect(page.locator('#view-dashboard')).toHaveClass(/\bactive\b/);
  await expect(page.locator('#q-transfer-input')).toHaveValue(
    'https://dp-drop.example/kept.bin\nhttps://dp-drop.example/a.bin\nmagnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa');
  await expect(page.locator('#q-transfer-input')).toBeFocused();
  await expect(lastToast(page)).toHaveText('2 links added to Quick Add: review them, then press Add.');
  await page.waitForTimeout(300);
  expect(uploads).toEqual([]);
});

test('the window cancels the default for drops over the page; text dropped on a field keeps the field\'s own insertion', async ({page}) => {
  await isolate(page);
  await mockUploads(page);
  await boot(page);
  const files = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  const text = await transfer(page, {text: 'https://dp-drop.example/t.bin'});
  for (const selector of ['#content', '#sidebar', 'body']) {
    expect((await fire(page, selector, 'dragover', files)).prevented, selector).toBe(true);
    expect((await fire(page, selector, 'drop', files)).prevented, selector).toBe(true);
    expect((await fire(page, selector, 'drop', text)).prevented, selector).toBe(true);
  }
  // Text onto the Quick Add field: the field's own; files onto it: still the window's.
  expect((await fire(page, '#q-transfer-input', 'dragover', text)).prevented).toBe(false);
  expect((await fire(page, '#q-transfer-input', 'drop', text)).prevented).toBe(false);
  expect((await fire(page, '#q-transfer-input', 'dragover', files)).prevented).toBe(true);
  expect((await fire(page, '#q-transfer-input', 'drop', files)).prevented).toBe(true);
});

test('folders are refused; one private-network question for every file of one submission', async ({page}) => {
  await isolate(page);
  await mockUploads(page);
  const uploads = [];
  await page.route(url => url.pathname === '/api/links/add-file', route => {
    const body = route.request().postData() || '';
    uploads.push([named(body), body.includes('name="allow_local_network"')]);
    if (!body.includes('name="allow_local_network"')) {
      return json(route, 409, {detail: {confirmation: 'local_network', hosts: ['192.168.77.5'],
        message: 'This transfer connects to an address on your private network.'}});
    }
    return json(route, 200, {ok: true, accepted: 1, items: [{id: 61}]});
  });
  await boot(page);

  // A dropped folder (webkitGetAsEntry says so) is refused by name, never read.
  await page.evaluate(() => {
    const folder = {kind: 'file', webkitGetAsEntry: () => ({isDirectory: true, name: 'Season 1'}), getAsFile: () => null};
    const event = new Event('drop', {bubbles: true, cancelable: true});
    Object.defineProperty(event, 'dataTransfer', {value: {types: ['Files'], items: [folder], files: [], getData: () => ''}});
    document.getElementById('content').dispatchEvent(event);
  });
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing added');
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText('1 unsupported (Season 1)');

  // Two link lists chosen together: asked once, both sent with the answer.
  await page.locator('#torrent-file-input').setInputFiles([
    {name: 'one.list', mimeType: 'text/plain', buffer: Buffer.from('http://192.168.77.5/a.bin\n')},
    {name: 'two.list', mimeType: 'text/plain', buffer: Buffer.from('http://192.168.77.5/b.bin\n')},
  ]);
  const dialog = page.locator('.dp-modal-dialog');
  await expect(dialog.locator('.dp-modal-title')).toHaveText('Connect to a local network address?');
  await dialog.locator('[data-modal-accept]').click();
  await expect(lastToast(page)).toHaveText('Added 2 downloads');
  expect(uploads).toEqual([['one.list', false], ['one.list', true], ['two.list', false], ['two.list', true]]);
  await expect(page.locator('.dp-modal-dialog')).toHaveCount(0);
});

test('each dropped torrent gets its own dialog and its own 120 s: the next file is submitted only once the last choice is settled', async ({page}) => {
  // A mocked server clock and the server's rule: a torrent's 120 s hold
  // starts when it is added (its manifest is its file) and is never extended;
  // once it passes, the transfer takes every file and offers nothing.
  await isolate(page);
  await mockUploads(page);
  const HOLD = 120;
  let now = 1e9;
  const holds = new Map();      // id -> deadline
  const decided = new Set();    // confirmed or cancelled
  const submitted = [];
  const cancelled = [];
  const idFor = {'one.torrent': 21, 'two.torrent': 22};
  const pendingIds = () => [...holds].filter(([id, until]) => !decided.has(id) && now < until).map(([id]) => id);
  const view = id => {
    const open = pendingIds().includes(id);
    return {eligible: true, mutable: open, manifest_id: `m-${id}`, decision: open ? 'pending' : 'explicit', file_count: 2,
      total_size_bytes: 2, entries: [{entry_id: `${id}-a`, name: 'a.bin', relative_path: 'a.bin', size_bytes: 1},
        {entry_id: `${id}-b`, name: 'b.bin', relative_path: 'b.bin', size_bytes: 1}],
      selected_entry_ids: [], auto_offer: open, auto_offer_until: holds.get(id), decision_deadline: open ? holds.get(id) : null,
      initially_available: true, server_now: now, file_selection_affordance: open ? 'choose' : 'none'};
  };
  await page.route(url => url.pathname === '/api/torrents/add-file', route => {
    const name = named(route.request().postData());
    const id = idFor[name];
    submitted.push(name);
    holds.set(id, now + HOLD);
    // As the server's pulse does once its manifest is bound: the offer.
    setTimeout(() => page.evaluate(offered => document.dispatchEvent(new CustomEvent(
      'downloadpulse:file-selection-available', {detail: {transfer_id: offered}})), id).catch(() => {}), 50);
    return json(route, 200, {id, name, status: 'pending', ok: true, items: [{id}]});
  });
  await page.route(url => url.pathname === '/api/file-selections/offers', route => json(route, 200, {offers:
    pendingIds().map(id => ({transfer_id: id, manifest_id: `m-${id}`, file_count: 2, decision_deadline: holds.get(id), auto_offer_until: holds.get(id)}))}));
  await page.route(url => /^\/api\/torrents\/2[12]\/file-selection$/.test(url.pathname), route =>
    json(route, 200, view(Number(route.request().url().match(/torrents\/(\d+)/)[1]))));
  await page.route(url => /^\/api\/torrents\/2[12]$/.test(url.pathname), route => {
    const id = Number(route.request().url().match(/torrents\/(\d+)/)[1]);
    return json(route, 200, {id, name: `Torrent ${id}`, files: [], events: [], access: {destroy: true}});
  });
  await page.route(url => /^\/api\/torrents\/2[12]\/cancel$/.test(url.pathname), route => {
    const id = Number(route.request().url().match(/torrents\/(\d+)/)[1]);
    cancelled.push(id);
    decided.add(id);
    return json(route, 200, {ok: true});
  });
  await page.route(url => /^\/api\/torrents\/2[12]\/file-selection\/confirm$/.test(url.pathname), route => {
    decided.add(Number(route.request().url().match(/torrents\/(\d+)/)[1]));
    return json(route, 200, {ok: true, decision: 'explicit'});
  });
  await boot(page);

  await drop(page, '#content', {files: [{name: 'one.torrent', body: 'd4:infoe'}, {name: 'two.torrent', body: 'd4:infoe'}]});
  const dialog = page.locator('#modal[data-dp-modal-mode="file-selection"]');
  const subtitle = page.locator('[data-dp-fs-subtitle]');
  const clock = page.locator('#modal-footer .dp-fs-clock');
  await expect(dialog).toBeVisible();
  await expect(subtitle).toHaveText('Torrent 21');
  await expect(clock).toHaveText(/^(2:00|1:59)$/);
  // The second torrent is not submitted while the first one's choice is open:
  // its decision time has not started.
  await page.waitForTimeout(300);
  expect(submitted).toEqual(['one.torrent']);

  // The user takes 100 s over the first, then cancels that one transfer.
  now += 100;
  await page.locator('#modal-footer .dp-fs-cancel').click();
  // The next is submitted only now, and its dialog opens with its own 120 s.
  await expect(subtitle).toHaveText('Torrent 22');
  await expect(dialog).toBeVisible();
  await expect(clock).toHaveText(/^(2:00|1:59)$/);
  expect(submitted).toEqual(['one.torrent', 'two.torrent']);
  expect(cancelled).toEqual([21]);
  await page.locator('#modal-footer .dp-fs-confirm').click();
  await expect(page.locator('#overlay')).not.toHaveClass(/\bopen\b/);
  // The batch ends after the last choice, with its one summary.
  await expect(lastToast(page)).toHaveText('Added 2 downloads');
  expect(cancelled).toEqual([21]);
});

test('a second drop while a batch is waiting on a choice runs after it, never alongside', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page, {ids: {'one.torrent': 31}});
  let open = true;
  const view = {eligible: true, mutable: true, manifest_id: 'm-31', decision: 'pending', file_count: 2, total_size_bytes: 2,
    entries: [{entry_id: 'a', name: 'a.bin', relative_path: 'a.bin', size_bytes: 1}, {entry_id: 'b', name: 'b.bin', relative_path: 'b.bin', size_bytes: 1}],
    selected_entry_ids: [], auto_offer: true, auto_offer_until: 4e9, decision_deadline: 4e9, initially_available: true,
    server_now: 1e9, file_selection_affordance: 'choose'};
  await page.route(url => url.pathname === '/api/file-selections/offers', route => json(route, 200, {offers: []}));
  await page.route(url => url.pathname === '/api/torrents/31/file-selection', route =>
    json(route, 200, open ? view : {...view, mutable: false, auto_offer: false, file_selection_affordance: 'none'}));
  await page.route(url => url.pathname === '/api/torrents/31', route =>
    json(route, 200, {id: 31, name: 'Torrent 31', files: [], events: [], access: {destroy: true}}));
  await page.route(url => url.pathname === '/api/torrents/31/file-selection/confirm', route => {
    open = false;
    return json(route, 200, {ok: true, decision: 'explicit'});
  });
  await boot(page);

  await drop(page, '#content', {files: [{name: 'one.torrent', body: 'd4:infoe'}]});
  await expect(page.locator('[data-dp-fs-subtitle]')).toHaveText('Torrent 31');
  // Handed over directly while the batch waits (a real drop on an open dialog is ignored by
  // design; a picked file or a drop made just before the dialog opened lands here).
  await page.evaluate(() => { window.DPTransferFiles.submitDropped({files: [new File(['<nzb/>'], 'later.nzb')]}); });
  await page.waitForTimeout(300);
  expect(uploads).toEqual([['/api/torrents/add-file', 'one.torrent']]);
  await page.locator('#modal-footer .dp-fs-confirm').click();
  await expect.poll(() => uploads.length).toBe(2);
  expect(uploads).toEqual([['/api/torrents/add-file', 'one.torrent'], ['/api/usenet/add-file', 'later.nzb']]);
});

// One transfer's read model for settled(), counted. ``view``: its fields over a pending timed offer.
async function selectionFor(page, id, view = {}) {
  const reads = {selection: 0, detail: 0};
  const base = {eligible: true, mutable: true, manifest_id: `m-${id}`, decision: 'pending', file_count: 2, total_size_bytes: 2,
    entries: [{entry_id: 'a', name: 'a.bin', relative_path: 'a.bin', size_bytes: 1}, {entry_id: 'b', name: 'b.bin', relative_path: 'b.bin', size_bytes: 1}],
    selected_entry_ids: [], auto_offer: true, auto_offer_until: 1e9 + 130, decision_deadline: 1e9 + 130, initially_available: true,
    server_now: 1e9, file_selection_affordance: 'choose'};
  await page.route(url => url.pathname === '/api/file-selections/offers', route => json(route, 200, {offers: []}));
  await page.route(url => url.pathname === `/api/torrents/${id}/file-selection`, route => { reads.selection += 1; return json(route, 200, {...base, ...view}); });
  await page.route(url => url.pathname === `/api/torrents/${id}`, route => { reads.detail += 1; return json(route, 200, {id, name: `Torrent ${id}`, files: [], events: [], access: {destroy: true}}); });
  return reads;
}

async function bootOnPausedClock(page) {
  await pauseClockBeforeBoot(page);
  await page.goto('/');
  await expect.poll(() => page.evaluate(() => Boolean(window.DPFileSelection && window.DPModal && window.DPI18n))).toBe(true);
}

test('waiting on a choice behind another dialog reads once, never again over two minutes, and ends at its deadline', async ({page}) => {
  await isolate(page);
  test.setTimeout(120_000);
  const reads = await selectionFor(page, 41);   // 130 s left on its decision time
  await bootOnPausedClock(page);
  await page.evaluate(() => {
    window.DPModal.open({mode: 'details', title: 'Another dialog', closeLabel: 'Close'});
    window.__settled = false;
    window.DPFileSelection.settled(41).then(() => { window.__settled = true; });
  });
  await expect.poll(() => reads.selection).toBe(1);
  await page.clock.runFor(120_000);   // two minutes, every timer fired on the way (60 of a 2 s poll)
  expect(reads).toEqual({selection: 1, detail: 0});
  expect(await page.evaluate(() => window.__settled)).toBe(false);
  await expect(page.locator('#modal[data-dp-modal-mode="file-selection"]')).toHaveCount(0);
  // No event came; its decision time ran out, and the batch moves on without asking again.
  await page.clock.runFor(10_500);
  await expect.poll(() => page.evaluate(() => window.__settled)).toBe(true);
  expect(reads).toEqual({selection: 1, detail: 0});
});

test('a collection of independent members (explicit-only, no deadline) settles at once; nothing timed to protect', async ({page}) => {
  await isolate(page);
  const reads = await selectionFor(page, 42, {explicit_only: true, file_count: 3, auto_offer_until: null, decision_deadline: null});
  await bootOnPausedClock(page);
  await page.evaluate(() => window.DPFileSelection.settled(42));
  expect(reads).toEqual({selection: 1, detail: 0});
  await expect(page.locator('#modal[data-dp-modal-mode="file-selection"]')).toHaveCount(0);
});

test('a picked file takes its turn in the same queue: it waits behind a batch waiting on a choice', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page, {ids: {'one.torrent': 43}});
  let open = true;
  const reads = await selectionFor(page, 43);
  await page.route(url => url.pathname === '/api/torrents/43/file-selection', route => {
    reads.selection += 1;
    return json(route, 200, open ? {eligible: true, mutable: true, manifest_id: 'm-43', decision: 'pending', file_count: 2, total_size_bytes: 2,
      entries: [{entry_id: 'a', name: 'a.bin', relative_path: 'a.bin', size_bytes: 1}, {entry_id: 'b', name: 'b.bin', relative_path: 'b.bin', size_bytes: 1}],
      selected_entry_ids: [], auto_offer: true, auto_offer_until: 4e9, decision_deadline: 4e9, initially_available: true, server_now: 1e9,
      file_selection_affordance: 'choose'} : {eligible: true, mutable: false, decision: 'explicit', file_selection_affordance: 'none'});
  });
  await page.route(url => url.pathname === '/api/torrents/43/file-selection/confirm', route => { open = false; return json(route, 200, {ok: true}); });
  await boot(page);
  await drop(page, '#content', {files: [{name: 'one.torrent', body: 'd4:infoe'}]});
  await expect(page.locator('[data-dp-fs-subtitle]')).toHaveText('Torrent 43');
  await page.locator('#torrent-file-input').setInputFiles({name: 'picked.nzb', mimeType: 'application/x-nzb', buffer: Buffer.from('<nzb/>')});
  await page.waitForTimeout(300);
  expect(uploads).toEqual([['/api/torrents/add-file', 'one.torrent']]);
  await page.locator('#modal-footer .dp-fs-confirm').click();
  await expect.poll(() => uploads.length).toBe(2);
  expect(uploads[1]).toEqual(['/api/usenet/add-file', 'picked.nzb']);
});

test('the parked desktop window cancels a dropped file\'s default too (the window guard, no overlay)', async ({page}) => {
  await isolate(page);
  await page.route(url => url.pathname === '/api/desktop/parked', route => new Promise(() => {}));   // the wait stays open
  await page.goto('/desktop-parked.html');
  await page.waitForFunction(() => Boolean(window.DPDropGuard));
  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  for (const type of ['dragenter', 'dragover', 'drop']) expect((await fire(page, 'body', type, data)).prevented).toBe(true);
  await expect(page.locator('#dp-drop-overlay')).toHaveCount(0);
  expect(new URL(page.url()).pathname).toBe('/desktop-parked.html');
});

test('right to left and reduced motion: the overlay stays centred, keeps no fade and no blur', async ({page}) => {
  await isolate(page);
  await page.emulateMedia({reducedMotion: 'reduce'});
  await boot(page);
  // The page shown in Arabic (this page only: the account's language is shared by other tests).
  await showLocale(page, 'ar', 'rtl');
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  const data = await transfer(page, {files: [{name: 'a.torrent', body: 'd4:infoe'}]});
  await fire(page, '#content', 'dragenter', data);
  await fire(page, '#content', 'dragover', data);
  await expect(overlay(page)).toHaveAttribute('data-state', 'accept');
  await expect(overlay(page).locator('.dp-drop-title:visible')).toHaveText('أفلِت لإضافة تنزيلات');
  const geometry = await page.evaluate(() => {
    const card = document.querySelector('.dp-drop-card').getBoundingClientRect();
    const s = getComputedStyle(document.getElementById('dp-drop-overlay'));
    return {centre: card.left + card.width / 2, width: innerWidth, transition: s.transitionDuration, blur: s.backdropFilter};
  });
  expect(Math.abs(geometry.centre - geometry.width / 2)).toBeLessThan(2);
  expect(geometry.transition.split(',').every(value => value.trim() === '0s')).toBe(true);
  expect(geometry.blur).toBe('none');
});

// V3 (1.0.12): a drop that adds nothing always says so. WebKitGTK hands the page a
// file manager's file drag as a link drag with an empty uri-list; plain text
// dropped off a field carries nothing to add either.
test('a drop with nothing to add says so: an empty link drag, plain text', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page);
  await boot(page);
  const empty = await page.evaluateHandle(() => {
    const data = new DataTransfer();
    data.setData('text/uri-list', '');
    data.setData('text/html', '<a href="file:///home/x/a.torrent">a.torrent</a>');
    return data;
  });
  await fire(page, '#content', 'dragenter', empty);
  await fire(page, '#content', 'drop', empty);
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing was added');
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText('Torrent, NZB, Metalink 4 or a list of links');
  await page.evaluate(() => document.querySelectorAll('#toasts .toast').forEach(node => node.remove()));
  const text = await transfer(page, {text: 'hello'});
  await fire(page, '#content', 'drop', text);
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing was added');
  expect(uploads).toEqual([]);
});

// V3 (1.0.12): the desktop window on Linux and macOS captures a drop in its shell; the
// supervisor reads the files, and the window's page (event desktop_drop) takes each one
// once and submits the drop as it submits its own (the overlay came from dp-native-drag, above).
test('a drop the desktop shell captured: the page takes its files and submits them as its own drop', async ({page}) => {
  await isolate(page);
  const uploads = await mockUploads(page);
  const taken = [];
  await page.route(url => url.pathname.startsWith('/api/desktop/drops/'), route => {
    const token = route.request().url().split('/').pop();
    taken.push(token);
    if (token === 'c'.repeat(32)) return json(route, 404, {detail: 'gone', code: 'desktop.drop_gone'});
    return route.fulfill({status: 200, contentType: 'application/octet-stream', body: 'd4:infoe'});
  });
  await boot(page);
  await page.evaluate(() => takeDesktopDrop({
    files: [{token: 'a'.repeat(32), name: 'one.torrent'}, {token: 'b'.repeat(32), name: 'two.nzb'},
            {token: 'c'.repeat(32), name: 'gone.torrent'}],
    refused: ['notes.pdf'], failed: 1, skipped: 0, links: ['https://dp-drop.example/x.bin'],
  }));
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Added 2 of 5');
  await expect(page.locator('#toasts .toast')).toHaveCount(1);   // one summary, no "Adding…" first
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText(
    '1 unsupported (notes.pdf), 2 not added 1 link added to Quick Add: review it, then press Add.');
  expect(taken).toEqual(['a'.repeat(32), 'b'.repeat(32), 'c'.repeat(32)]);
  expect(uploads).toEqual([['/api/torrents/add-file', 'one.torrent'], ['/api/usenet/add-file', 'two.nzb']]);
  await expect(page.locator('#q-transfer-input')).toHaveValue('https://dp-drop.example/x.bin');

  // Nothing at all to add (every entry refused by the shell's reader): it says so.
  await page.evaluate(() => takeDesktopDrop({files: [], refused: [], failed: 0, skipped: 0, links: []}));
  await expect(lastToast(page).locator('.dp-toast-title')).toHaveText('Nothing was added');

  // A dialog open: nothing is taken, and it says why, as a drop on the page does.
  taken.length = 0;
  await page.evaluate(() => window.DPModal.open({mode: 'details', title: 'x'}));
  await page.evaluate(() => takeDesktopDrop({files: [{token: 'd'.repeat(32), name: 'three.torrent'}],
                                              refused: [], failed: 0, skipped: 0, links: []}));
  await expect(lastToast(page).locator('.dp-toast-body')).toHaveText('Close the open dialog, then drop again.');
  expect(taken).toEqual([]);
});
