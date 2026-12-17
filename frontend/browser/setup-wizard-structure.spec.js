const { test, expect } = require('@playwright/test');

/* DP 1.0.14 setup wizard: page structure and nested views.
 *
 * The six pages' structure inside the one wizard shell: Welcome's product
 * logo, explanation and Change Language row, whose list is a view of the same
 * dialog (no second dialog); Download Directory's Browse as the Settings
 * folder browser shown as a view of the same dialog; Deployment's centred
 * cards; Administrator's explanation and centred notes, only where an
 * account is being created; Premium Services' Optional badge and its
 * services wearing their own artwork; Getting Started's steps and its
 * sign-in note, only where Finish really signs the Administrator in again.
 * A view chooses a draft only: the page's own Next is still the one commit,
 * and the preview commits nothing.
 *
 * Real open runtime; the setup record and deployment type are emulated in
 * this browser where a new installation is needed (labelled mocks of the
 * server's facts: backend/tests/test_setup_lifecycle.py proves its own rules),
 * and a not-selectable folder is one synthetic listing. Every change a case
 * makes is put back. Locators are roles, data hooks and catalog keys. */

/* The development preview (Test First-Run Wizard) is hidden unless the server
 * offers it (`setup_preview`: a development build started with
 * DOWNLOADPULSE_SETUP_PREVIEW=1, proven in backend/tests/test_setup_lifecycle.py).
 * These cases use the preview to reach the first-run pages, so the page reads
 * `setup_preview: true` in the one setup-state answer -- a labelled mock of
 * that one server fact, standing for the opt-in; W11 reads the real default. */
async function offerPreview(page) {
  // In the page, after every route a case installs (an emulated record stays the case's own): only
  // `setup_preview` is added to the answer, whatever else it says.
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await fetch(input, init);
      const url = new URL(typeof input === 'string' ? input : input.url, location.href);
      if (url.pathname !== '/api/setup/state' || !response.ok) return response;
      const body = await response.clone().json().catch(() => null);
      if (!body || typeof body !== 'object') return response;
      return new Response(JSON.stringify({...body, setup_preview: true}), {status: response.status, statusText: response.statusText, headers: response.headers});
    };
  });
}

/* Page turns slide (ui-motion.js); these cases read each page as it stands, so they run with reduced motion,
 * where a turn is immediate -- the motion itself is R30 and R32's (setup-wizard-structure.spec.js). */
async function load(page, {width = 1280, height = 900, motion = false, preview = true} = {}) {
  await page.emulateMedia({reducedMotion: motion ? 'no-preference' : 'reduce'});
  await page.setViewportSize({width, height});
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  if (preview) await offerPreview(page);
  await page.goto('/');
  await expect(page.locator('#sidebar .nav-item[data-view="dashboard"]')).toBeAttached();
  await page.evaluate(() => window.DPI18n.ready);
}

const wizard = page => page.locator('.dp-modal-dialog.dp-setup-dialog');
const t = (page, key, values) => page.evaluate(([key, values]) => window.DPI18n.t(key, values), [key, values]);
const setLocale = (page, locale) => page.evaluate(locale => window.DPI18n.setLocale(locale), locale);
const call = (page, method, path, body) => page.evaluate(([method, path, body]) => window.downloadPulseAuth.fetch(path, {
  method, headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined,
}).then(async response => ({status: response.status, body: await response.json().catch(() => null)})), [method, path, body]);
// Next (or Save, or Finish), and its answer: while an accept is pending the dialog is busy
// (ui-settings-modal.js), and a second one then is ignored by design.
const accept = async page => {
  await wizard(page).locator('[data-modal-accept]').click();
  await page.waitForFunction(() => !document.querySelector('.dp-setup-dialog[aria-busy="true"]')).catch(() => {});
};
const title = async (page, key) => expect(wizard(page).locator('.dp-modal-title')).toHaveText(await t(page, key));

/* Every write the page sends, except the page's own aria2 reachability probe. */
function writes(page) {
  const sent = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== 'GET' && path !== '/api/settings/test-aria2') sent.push(`${request.method()} ${path}`);
  });
  return sent;
}

/* An Admin's rerun, from Welcome. */
async function rerun(page) {
  await call(page, 'DELETE', '/api/setup/rerun');
  await page.evaluate(() => window.DPSetupWizard.rerun());
  await expect(wizard(page)).toBeVisible();
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
}

/* The development preview (Test First-Run Wizard), from a rerun's Welcome. */
async function preview(page) {
  await rerun(page);
  await wizard(page).locator('[data-setup-preview]').click();
  await expect(wizard(page).locator('.dp-setup-preview-note')).toBeVisible();
}

/* A preview walked to a page of the chosen deployment's roster. */
async function previewAt(page, pageClass, {type = 'server'} = {}) {
  await preview(page);
  for (let i = 0; i < 6 && !(await wizard(page).locator(pageClass).count()); i += 1) {
    if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator(`[data-deployment="${type}"]`).click();
    await accept(page);
  }
  await expect(wizard(page).locator(pageClass)).toBeVisible();
}

/* Close every wizard: a view's Cancel returns to its page, and a preview's Close
 * returns to the rerun it came from (a new dialog, opened only once the preview's
 * own has closed and the setup state is read again), which closes too. Each
 * Close waits for the state it leads to, never a fixed time. */
async function end(page) {
  const views = '.dp-setup-language-view, .dp-setup-directory-view, .dp-setup-provider';
  for (let i = 0; i < 4 && await wizard(page).count(); i += 1) {
    const inView = await wizard(page).locator(views).count() > 0;
    const inPreview = await wizard(page).locator('.dp-setup-preview-note').count() > 0;
    const closing = await wizard(page).elementHandle();
    await page.evaluate(() => document.querySelector('.dp-setup-dialog [data-modal-cancel]')?.click());
    if (inView) { await expect(wizard(page).locator(views)).toHaveCount(0); continue; }
    // The dialog itself leaves (after its exit motion, if any) ...
    await page.waitForFunction(dialog => !dialog.isConnected, closing);
    // ... and a preview's rerun is opened in its place.
    if (inPreview) await expect(wizard(page)).toBeVisible();
  }
  await expect(wizard(page)).toHaveCount(0);
  await call(page, 'DELETE', '/api/setup/rerun');
}

/* A new installation (emulated): the setup record and the deployment type
 * this browser is shown, for a page only a new installation reaches. */
// A Standalone server's record past its password page is a browser signed in with it (1.0.4).
async function newInstallation(page, {deployment, phase, administrator = 'none',
  signedIn = deployment === 'standalone' && ['premium_services', 'getting_started'].includes(phase)}) {
  const state = {initial: {complete: false, phase, administrator}, rerun: null};
  await page.route(url => url.pathname === '/app.js', async route => {
    const body = (await (await route.fetch()).text()).replace(/^window\.downloadPulseAuthority=Object\.freeze\((.*)\);$/m,
      (_, json) => `window.downloadPulseAuthority=Object.freeze(${JSON.stringify({...JSON.parse(json), deployment_type: deployment,
        ...(signedIn ? {authenticated: true} : {})})});`);
    await route.fulfill({status: 200, contentType: 'application/javascript', body});
  });
  await page.route(url => url.pathname === '/api/setup/state', route => route.fulfill({status: 200,
    contentType: 'application/json', body: JSON.stringify(state)}));
}

const rect = locator => locator.evaluate(node => { const r = node.getBoundingClientRect(); return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height}; });

test('R01: Welcome: the product logo, the explanation, one rule above the Change Language row, Next, and the preview entry beneath', async ({page}) => {
  await load(page);
  await rerun(page);
  const mark = wizard(page).locator('.dp-modal-title-icon > dp-logo');
  await expect(mark).toHaveCount(1);
  await expect(mark.locator('svg .dp-logo-surface')).toHaveCount(1);
  // Its own gradients: the sidebar's copy keeps the logo's ids, this copy has its own.
  const ids = await mark.evaluate(node => [...node.querySelectorAll('[id]')].map(element => element.id));
  expect(ids.length).toBeGreaterThan(0);
  for (const id of ids) expect(await page.locator(`[id="${id}"]`).count()).toBe(1);
  await expect(wizard(page).locator('.dp-modal-title-hint')).toHaveText(await t(page, 'setup.welcome.tagline'));
  const paragraphs = wizard(page).locator('.dp-setup-welcome .dp-setup-copy p');
  await expect(paragraphs).toHaveCount(3);
  for (const [index, key] of ['setup.welcome.body.thanks', 'setup.welcome.body.guide', 'setup.welcome.body.next'].entries()) {
    await expect(paragraphs.nth(index)).toHaveText(await t(page, key));
  }
  // No list on the page itself: the row, its button, one rule above and none beneath.
  await expect(wizard(page).locator('.dp-setup-welcome .dp-language-list')).toHaveCount(0);
  const row = wizard(page).locator('.dp-setup-language-row');
  await expect(row.locator('.dp-setup-label')).toHaveText(await t(page, 'setup.welcome.change_language'));
  await expect(row.locator('.dp-setup-hint')).toHaveText(await t(page, 'setup.welcome.change_language_hint'));
  const button = row.locator('[data-setup-language]');
  await expect(button).toHaveAttribute('aria-label', await t(page, 'setup.welcome.language_button', {language: 'English'}));
  const rules = await row.evaluate(node => ({above: getComputedStyle(node).borderTopWidth, beneath: getComputedStyle(node).borderBottomWidth}));
  expect(rules).toEqual({above: '1px', beneath: '0px'});
  await expect(wizard(page).locator('[data-modal-accept]')).toHaveText(await t(page, 'setup.action.next'));
  // The development preview's entry: centred, beneath the language row.
  const entry = wizard(page).locator('.dp-setup-preview-entry');
  const [rowBox, entryBox, buttonBox] = [await rect(row), await rect(entry), await rect(entry.locator('button'))];
  expect(entryBox.top).toBeGreaterThanOrEqual(rowBox.bottom - 1);
  expect(Math.abs((buttonBox.left + buttonBox.right) / 2 - (entryBox.left + entryBox.right) / 2)).toBeLessThan(2);
  await end(page);
});

test('R02: the language view is a view of the same dialog: Back and Escape return unchanged, a row is shown at once and saved only by Next', async ({page}) => {
  await load(page);
  const before = (await call(page, 'GET', '/api/settings/default-locale')).body;
  await rerun(page);
  const sent = writes(page);
  const overlays = await page.locator('.dp-modal-overlay').count();
  const button = wizard(page).locator('[data-setup-language]');
  await button.click();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(overlays);
  await title(page, 'setup.welcome.change_language');
  await expect(wizard(page).locator('.dp-modal-title-hint')).toHaveText(await t(page, 'setup.welcome.change_language_hint'));
  await expect(wizard(page).locator('[data-modal-accept]')).toBeHidden();
  await expect(wizard(page).locator('[data-modal-cancel]')).toHaveText(await t(page, 'settings.common.back'));
  await expect(wizard(page).locator('[data-modal-action="back"]')).toBeHidden();
  await expect(wizard(page).locator('.dp-language-option[aria-checked="true"]')).toBeFocused();
  // The progress stays on Welcome.
  await expect(wizard(page).locator('.dp-setup-progress-step').first()).toHaveAttribute('aria-current', 'step');
  // A language change while it is open re-says the list's name in place.
  expect(await setLocale(page, 'en-XA')).toBe('en-XA');
  await expect(wizard(page).locator('.dp-language-list')).toHaveAttribute('aria-label', await t(page, 'setup.welcome.change_language'));
  expect(await setLocale(page, 'en')).toBe('en');
  // Back: Welcome again, nothing chosen, focus on the button that opened it.
  await wizard(page).locator('[data-modal-cancel]').click();
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  await expect(button).toBeFocused();
  await expect(button).toHaveAttribute('data-language', before.configured || before.locale);
  // Escape (a rerun's dialog is dismissible) leaves the view, not the wizard.
  await button.click();
  await page.keyboard.press('Escape');
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  // A row: shown at once, back on Welcome, nothing written yet.
  await button.click();
  await wizard(page).locator('.dp-language-option[data-value="de"]').click();
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  await expect(page.locator('html')).toHaveAttribute('lang', 'de');
  await expect(button).toHaveAttribute('data-language', 'de');
  expect(sent).toEqual([]);
  // Next saves it, once, as the installation's default.
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  expect(sent.filter(entry => entry === 'PUT /api/settings/default-locale')).toHaveLength(1);
  expect((await call(page, 'GET', '/api/settings/default-locale')).body.configured).toBe('de');
  await end(page);
  await call(page, 'PUT', '/api/settings/default-locale', {locale: before.configured || before.locale});
  await page.evaluate(() => window.downloadPulseAuth.fetch('/api/account/locale').then(response => response.json())
    .then(own => window.DPLanguagePicker.language(own.locale)).then(window.DPLanguagePicker.apply));
});

test('R03: Browse shows the Settings folder browser as a view of the same dialog: Use This Folder fills the field, Back keeps it, Next alone saves', async ({page}) => {
  await load(page);
  const original = (await call(page, 'GET', '/api/settings')).body.download_folder;
  // A folder to go into, whatever the Download Folder holds (a fresh
  // installation's is empty): the listing is synthetic and offers the
  // server's own /tmp (real and writable, so the server accepts the save),
  // and the save is real.
  const childPath = '/tmp';
  const capacity = {total_bytes: 2 * 1024 ** 3, free_bytes: 1024 ** 3};
  const here = path => ({name: path.split('/').pop() || '/', path, accessible: true, writable: true, selectable: true,
    reason: 'none', capacity});
  await page.route(url => url.pathname === '/api/settings/directories', route => {
    const at = new URL(route.request().url()).searchParams.get('path') || original;
    route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(at === childPath
      ? {current: here(childPath), parent: original, children: []}
      : {current: here(original), parent: '/', children: [{name: 'tmp', path: childPath, accessible: true,
        writable: null, selectable: null, reason: 'not_validated'}]})});
  });
  await rerun(page);
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  const copy = wizard(page).locator('.dp-setup-directory .dp-setup-copy p');
  await expect(copy.nth(0)).toHaveText(await t(page, 'setup.directory.body.purpose'));
  await expect(copy.nth(1)).toHaveText(await t(page, 'setup.directory.body.choose'));
  const field = wizard(page).locator('#dp-setup-download-folder');
  await expect(field).toHaveValue(original);
  const sent = writes(page);
  const overlays = await page.locator('.dp-modal-overlay').count();
  const browse = wizard(page).locator('[data-setup-browse]');

  await browse.click();
  await expect(page.locator('.dp-settings-directory-dialog')).toHaveCount(0);       // never a second dialog
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(overlays);
  const browser = wizard(page).locator('.dp-setup-directory-view .dp-settings-directory-browser');
  await expect(browser).toBeVisible();
  await title(page, 'directory_picker.download.title');
  await expect(wizard(page).locator('[data-modal-accept]')).toHaveText(await t(page, 'directory_picker.accept'));
  // FRW-01: the folder view returns with Back, as the language view does -- never Cancel.
  await expect(wizard(page).locator('[data-modal-cancel]')).toHaveText(await t(page, 'settings.common.back'));
  await expect(browser.locator('[data-directory-current-path]')).toHaveText(original);
  await expect(wizard(page).locator('[data-modal-accept]')).toBeEnabled();
  // Into a folder, then Back: the field as it was.
  const child = browser.locator(`[data-directory-row][data-path="${childPath}"]`);
  await child.click();
  await expect(browser.locator('[data-directory-current-path]')).toHaveText(childPath);
  await wizard(page).locator('[data-modal-cancel]').click();
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  await expect(field).toHaveValue(original);
  await expect(browse).toBeFocused();
  // Into the folder again, Use This Folder: the field holds it, nothing saved.
  await browse.click();
  await browser.locator(`[data-directory-row][data-path="${childPath}"]`).click();
  await expect(browser.locator('[data-directory-current-path]')).toHaveText(childPath);
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  await expect(field).toHaveValue(childPath);
  expect(sent).toEqual([]);
  expect((await call(page, 'GET', '/api/settings')).body.download_folder).toBe(original);
  // Next saves it.
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-directory')).toHaveCount(0);
  expect((await call(page, 'GET', '/api/settings')).body.download_folder).toBe(childPath);
  await end(page);
  await page.evaluate(folder => window.DPSettingsPage.writeDocument({download_folder: folder}), original);
  expect((await call(page, 'GET', '/api/settings')).body.download_folder).toBe(original);
});

test('R04: a folder the server says cannot be chosen keeps Use This Folder disabled; Escape returns with the field unchanged (synthetic listing)', async ({page}) => {
  await load(page);
  await page.route(url => url.pathname === '/api/settings/directories', route => route.fulfill({status: 200,
    contentType: 'application/json', body: JSON.stringify({
      current: {path: '/synthetic/read-only', selectable: false, reason: 'read_only', capacity: null},
      parent: '/synthetic', children: [],
    })}));
  await rerun(page);
  await accept(page);
  const field = wizard(page).locator('#dp-setup-download-folder');
  const draft = await field.inputValue();
  await wizard(page).locator('[data-setup-browse]').click();
  const browser = wizard(page).locator('.dp-settings-directory-browser');
  await expect(browser.locator('[data-directory-current-state]')).toHaveText(
    await t(page, 'directory_picker.not_selectable', {reason: await t(page, 'directory_picker.reason.read_only')}));
  await expect(wizard(page).locator('[data-modal-accept]')).toBeDisabled();
  await page.keyboard.press('Escape');
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  await expect(field).toHaveValue(draft);
  // Back on the page, its Next is enabled again.
  await expect(wizard(page).locator('[data-modal-accept]')).toBeEnabled();
  await end(page);
});

test('R05: Deployment: the explanation, then two centred cards -- name, mark, meaning -- side by side, stacked at 320px; the radio group unchanged', async ({page}) => {
  await load(page);
  await previewAt(page, '.dp-setup-deployment');
  // The approved heading (it read Deployment Mode).
  await expect(wizard(page).locator('.dp-modal-title')).toHaveText('Deployment Type');
  await expect(wizard(page).locator('.dp-setup-choices')).toHaveAttribute('aria-label', 'Deployment Type');
  await expect(wizard(page).locator('.dp-modal-title-hint')).toHaveText(await t(page, 'setup.deployment.tagline'));
  await expect(wizard(page).locator('.dp-setup-deployment .dp-setup-copy p').first()).toHaveText(
    (await t(page, 'setup.deployment.body.types')));
  await expect(wizard(page).locator('.dp-setup-deployment .dp-setup-copy b')).toHaveText(
    [await t(page, 'settings.deployment.standalone'), await t(page, 'settings.deployment.server')]);
  for (const [type, glyph] of [['standalone', 'monitor'], ['server', 'server']]) {
    const card = wizard(page).locator(`[data-deployment="${type}"]`);
    const order = await card.evaluate(node => [...node.children].map(child => child.className));
    expect(order).toEqual(['dp-setup-choice-name', 'dp-setup-choice-glyph', 'dp-setup-choice-text']);
    await expect(card.locator(`svg[data-dp-lucide="${glyph}"]`)).toHaveCount(1);
    expect(await card.evaluate(node => getComputedStyle(node).textAlign)).toBe('center');
  }
  const [a, b] = [await rect(wizard(page).locator('[data-deployment="standalone"]')), await rect(wizard(page).locator('[data-deployment="server"]'))];
  expect(Math.abs(a.top - b.top)).toBeLessThan(1);
  expect(Math.abs(a.height - b.height)).toBeLessThan(1);
  // The radio group: arrows choose, one tab stop.
  await wizard(page).locator('[data-deployment="server"]').click();
  await wizard(page).locator('[data-deployment="server"]').press('ArrowLeft');
  await expect(wizard(page).locator('[data-deployment="standalone"]')).toHaveAttribute('aria-checked', 'true');
  await expect(wizard(page).locator('[data-deployment="standalone"]')).toBeFocused();
  await end(page);
  await page.setViewportSize({width: 320, height: 640});
  await previewAt(page, '.dp-setup-deployment');
  const [c, d] = [await rect(wizard(page).locator('[data-deployment="standalone"]')), await rect(wizard(page).locator('[data-deployment="server"]'))];
  expect(d.top).toBeGreaterThanOrEqual(c.bottom);
  await end(page);
});

test('R06: Administrator Setup explains why only where an account is created, with the notes centred; a resubmission says so in its heading (emulated record)', async ({page}) => {
  await load(page);
  await previewAt(page, '.dp-setup-administrator');
  await expect(wizard(page).locator('.dp-modal-title-hint')).toHaveText(await t(page, 'setup.administrator.tagline'));
  await expect(wizard(page).locator('.dp-setup-administrator .dp-setup-copy p')).toHaveText(await t(page, 'setup.administrator.body'));
  // Creating the account: only what Next does (the accounts and OIDC pointers were retired here).
  const notes = wizard(page).locator('.dp-setup-administrator .dp-setup-notes p');
  await expect(notes).toHaveCount(1);
  await expect(notes.first()).toHaveText(await t(page, 'setup.administrator.sign_in_on'));
  expect(await notes.first().evaluate(node => getComputedStyle(node).textAlign)).toBe('center');
  await expect(wizard(page).locator('.dp-setup-administrator [data-i18n="setup.administrator.more_accounts"], .dp-setup-administrator [data-i18n="setup.administrator.oidc"]')).toHaveCount(0);
  // The fields come after the explanation, the notes after the fields.
  const [copy, last, firstNote] = [await rect(wizard(page).locator('.dp-setup-administrator .dp-setup-copy')),
    await rect(wizard(page).locator('[data-setup-field="confirm"]')), await rect(notes.first())];
  expect(last.top).toBeGreaterThan(copy.bottom);
  expect(firstNote.top).toBeGreaterThan(last.bottom);
  await end(page);
  // The rerun's guidance: no creation explanation.
  if (await page.evaluate(() => window.downloadPulseAuth.authority.deployment_type) === 'server') {
    await rerun(page);
    await accept(page); await accept(page);
    await expect(wizard(page).locator('.dp-setup-administrator')).toBeVisible();
    await expect(wizard(page).locator('.dp-setup-administrator .dp-setup-copy')).toHaveCount(0);
    // Its guidance and its way to Users & Access are intact.
    await expect(wizard(page).locator('.dp-setup-administrator [data-i18n="setup.administrator.oidc"]')).toBeVisible();
    await expect(wizard(page).locator('[data-setup-users]')).toBeVisible();
    await end(page);
  }
  // A new Server installation whose Administrator was created but not confirmed (not signed in as it).
  await newInstallation(page, {deployment: 'server', phase: 'administrator', administrator: 'pending'});
  await load(page);
  await expect(wizard(page).locator('.dp-setup-administrator')).toBeVisible();
  await expect(wizard(page).locator('.dp-modal-title-hint')).toHaveText(await t(page, 'setup.administrator.resubmit'));
  await expect(wizard(page).locator('.dp-setup-administrator .dp-setup-copy')).toHaveCount(0);
  await expect(wizard(page).locator('[data-i18n="setup.administrator.tagline"]')).toHaveCount(0);
});

test('R07: Premium Services: the Optional badge between the progress and the title, on this page and its provider views only; each service wears its own artwork', async ({page}) => {
  await load(page);
  await previewAt(page, '.dp-setup-premium');
  const badge = wizard(page).locator('.dp-setup-optional');
  await expect(badge).toBeVisible();
  await expect(badge).toHaveText(await t(page, 'setup.premium.optional'));
  // Korean says optional (선택 사항), not \"selection\" (선택).
  const ko = await page.evaluate(() => fetch('/i18n/ko.json').then(response => response.json()));
  expect((ko.messages || ko)['setup.premium.optional']).toBe('선택 사항');
  const [progress, badgeBox, titleLine] = [await rect(wizard(page).locator('.dp-setup-progress')), await rect(badge),
    await rect(wizard(page).locator('.dp-modal-title-line'))];
  expect(badgeBox.top).toBeGreaterThanOrEqual(progress.bottom);
  expect(badgeBox.bottom).toBeLessThanOrEqual(titleLine.top);
  // Yellow: the theme's caution colour.
  const colours = await badge.evaluate(node => {
    const probe = document.createElement('span');
    probe.style.color = 'var(--dp-state-caution)';
    node.after(probe);
    const expected = getComputedStyle(probe).color;
    probe.remove();
    return {shown: getComputedStyle(node).color, expected};
  });
  expect(colours.shown).toBe(colours.expected);
  await expect(wizard(page).locator('.dp-setup-premium .dp-setup-copy p').nth(1).locator('b')).toHaveText(
    await page.evaluate(() => window.DPI18n.rich('setup.premium.body.optional').querySelector('b').textContent));
  const rows = await wizard(page).locator('[data-service]').evaluateAll(nodes => nodes.map(node => {
    const art = node.querySelector('.dp-setup-service-art');
    const copy = node.querySelector('.dp-setup-service-copy');
    const name = copy.querySelector('.dp-setup-service-name').getBoundingClientRect();
    const state = copy.querySelector('.dp-setup-service-state').getBoundingClientRect();
    const end = getComputedStyle(node).direction === 'rtl'
      ? art.getBoundingClientRect().left >= copy.getBoundingClientRect().right - 1
      : art.getBoundingClientRect().right <= copy.getBoundingClientRect().left + 1;
    return {id: node.dataset.service, logo: art.querySelector('img')?.getAttribute('src') || null,
      chip: art.querySelector('.dp-settings-protocol-chip')?.dataset.protocol || null, artFirst: end, nameAbove: name.bottom <= state.top + 1};
  }));
  expect(rows).toEqual([
    {id: 'usenet', logo: '/icons/lucide/newspaper.svg', chip: 'usenet', artFirst: true, nameAbove: true},
    {id: 'alldebrid', logo: '/icons/providers/alldebrid.svg', chip: null, artFirst: true, nameAbove: true},
    {id: 'debridlink', logo: '/icons/providers/debrid-link.svg', chip: null, artFirst: true, nameAbove: true},
    {id: 'premiumize', logo: '/icons/providers/premiumize.svg', chip: null, artFirst: true, nameAbove: true},
    {id: 'realdebrid', logo: '/icons/providers/real-debrid.svg', chip: null, artFirst: true, nameAbove: true},
    {id: 'torbox', logo: '/icons/providers/torbox.svg', chip: null, artFirst: true, nameAbove: true},
  ]);
  // The provider's artwork is its Settings card's own mark.
  await wizard(page).locator('[data-service="alldebrid"]').click();
  await expect(wizard(page).locator('.dp-setup-provider-surface .dp-settings-provider-card--alldebrid')).toBeVisible();
  await expect(badge).toBeVisible();
  await wizard(page).locator('[data-modal-cancel]').click();
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-getting-started')).toBeVisible();
  await expect(badge).toBeHidden();
  await end(page);
});

/* The substantive island of each provider's card: its credential row, its
 * account island, or Usenet's server collection. */
const ISLAND = '.dp-settings-alldebrid-key-row, .dp-settings-debridlink-key-row, .dp-settings-premiumize-key-row, '
  + '.dp-settings-account-island, .dp-usenet-servers';

for (const [width, height] of [[1280, 900], [320, 640]]) {
  test(`R08: at ${width}px each provider's card takes the body's width and its island sits evenly in the card body: the same space above as below`, async ({page}) => {
    await load(page, {width, height});
    await previewAt(page, '.dp-setup-premium');
    for (const id of ['usenet', 'alldebrid', 'debridlink', 'premiumize', 'realdebrid', 'torbox']) {
      await wizard(page).locator(`[data-service="${id}"]`).click();
      const card = wizard(page).locator(`.dp-setup-provider-surface .dp-settings-provider-card--${id}`);
      await expect(card).toBeVisible();
      const g = await card.evaluate((node, selector) => {
        const r = element => element.getBoundingClientRect();
        const body = node.closest('.dp-setup-body');
        const style = getComputedStyle(body);
        const cardBody = node.querySelector(':scope > .card-body');
        const island = cardBody.querySelector(selector);
        const field = node.querySelector('.dp-action-field');
        const islandStyle = getComputedStyle(island);
        const islandContent = r(island).width - ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth']
          .reduce((sum, name) => sum + parseFloat(islandStyle[name]), 0);
        return {islandContent, card: r(node).width, inner: r(body).width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
          cardBody: r(cardBody).width, island: r(island).width, field: field ? r(field).width : null,
          above: r(island).top - r(cardBody).top, below: r(cardBody).bottom - r(island).bottom,
          padding: parseFloat(getComputedStyle(cardBody).paddingTop),
          cardTop: r(node).top - r(body).top, bodyPadding: parseFloat(style.paddingTop),
          marginBottom: parseFloat(getComputedStyle(node).marginBottom)};
      }, ISLAND);
      // The card spans the body; the island spans the card body.
      expect(Math.abs(g.card - g.inner), id).toBeLessThan(2);
      expect(g.island, id).toBeGreaterThan(g.cardBody * 0.9);
      // The key field fills its island's content width (never squeezed beside its title).
      if (['alldebrid', 'debridlink', 'premiumize'].includes(id)) expect(Math.abs(g.field - g.islandContent), id).toBeLessThan(1);
      // The island: the card body's own padding above and below, nothing else.
      expect(Math.abs(g.above - g.below), `${id} above ${g.above} below ${g.below}`).toBeLessThan(1);
      expect(Math.abs(g.above - g.padding), id).toBeLessThan(1);
      // The card: the body's padding above, no margin of its own below.
      expect(Math.abs(g.cardTop - g.bodyPadding), id).toBeLessThan(1);
      expect(g.marginBottom, id).toBe(0);
      await wizard(page).locator('[data-modal-cancel]').click();
    }
    await end(page);
  });
}

test('R08b: Settings keeps its content-bounded credential island and the account card\'s reserved status row', async ({page}) => {
  await load(page);
  await page.evaluate(() => window.nav(document.querySelector('#sidebar .nav-item[data-view="settings"]')));
  const allDebrid = page.locator('#view-settings .dp-settings-provider-card--alldebrid');
  await expect(allDebrid).toBeVisible();
  await allDebrid.locator('.dp-settings-disclosure').click();
  await expect(allDebrid.locator('.dp-settings-alldebrid-key-row')).toBeVisible();
  const row = await allDebrid.locator('.dp-settings-alldebrid-key-row').evaluate(node => ({
    direction: getComputedStyle(node).flexDirection, ratio: node.getBoundingClientRect().width / node.closest('.card-body').getBoundingClientRect().width}));
  expect(row.direction).toBe('row');
  expect(row.ratio).toBeLessThan(0.75);
  const reserved = await page.locator('#view-settings .dp-settings-provider-card--realdebrid .dp-settings-provider-status-line').evaluate(node => ({
    empty: node.childNodes.length === 0, height: parseFloat(getComputedStyle(node).height), gap: parseFloat(getComputedStyle(node).marginBottom)}));
  expect(reserved.empty).toBe(true);
  expect(reserved.height).toBe(18);          // 1.5em of its 12px
  expect(reserved.gap).toBe(14);
});

test('R09: Getting Started: no empty illustration; the introduction and three steps; no sign-in note in a preview or a rerun', async ({page}) => {
  await load(page);
  await previewAt(page, '.dp-setup-getting-started');
  await expect(wizard(page).locator('.dp-setup-illustration, figure')).toHaveCount(0);
  await expect(wizard(page).locator('.dp-setup-getting-started .dp-setup-copy p')).toHaveText(await t(page, 'setup.getting_started.body'));
  const steps = wizard(page).locator('.dp-setup-steps > li');
  await expect(steps).toHaveCount(3);
  for (const [index, key] of ['setup.getting_started.step.open', 'setup.getting_started.step.add', 'setup.getting_started.step.monitor'].entries()) {
    await expect(steps.nth(index)).toHaveText(await t(page, key));
    await expect(steps.nth(index).locator('b')).toHaveCount(1);
  }
  await expect(wizard(page).locator('[data-i18n="setup.getting_started.sign_in"]')).toHaveCount(0);
  await expect(wizard(page).locator('[data-modal-accept]')).toHaveText(await t(page, 'setup.action.finish'));
  await end(page);
  await rerun(page);
  for (let i = 0; i < 5 && !(await wizard(page).locator('.dp-setup-getting-started').count()); i += 1) await accept(page);
  await expect(wizard(page).locator('[data-i18n="setup.getting_started.sign_in"]')).toHaveCount(0);
  await end(page);
});

for (const [deployment, administrator, shown] of [['server', 'created', true], ['standalone', 'none', false]]) {
  test(`R10: initial ${deployment} setup at Getting Started: the sign-in note ${shown ? 'at the bottom, apart from the steps' : 'is absent'} (emulated record)`, async ({page}) => {
    await newInstallation(page, {deployment, phase: 'getting_started', administrator});
    for (const [width, height] of [[1280, 900], [320, 568]]) {
      await load(page, {width, height});
      await expect(wizard(page).locator('.dp-setup-getting-started')).toBeVisible();
      const note = wizard(page).locator('.dp-setup-sign-in-note');
      await expect(note).toHaveCount(shown ? 1 : 0);
      if (!shown) continue;
      await expect(note).toHaveText(await t(page, 'setup.getting_started.sign_in'));
      const box = await note.evaluate(node => {
        const body = node.closest('.dp-setup-body');
        body.scrollTop = body.scrollHeight;
        const steps = body.querySelector('.dp-setup-steps').getBoundingClientRect();
        const footer = node.closest('.dp-modal-dialog').querySelector('.dp-modal-footer').getBoundingClientRect();
        const r = node.getBoundingClientRect();
        const b = body.getBoundingClientRect();
        return {apart: r.top >= steps.bottom + 8, inBody: r.bottom <= b.bottom + 1, aboveFooter: r.bottom <= footer.top + 1,
          // The page's last content: the end of its controls group (nothing of the page follows it).
          atBottom: !node.nextElementSibling,
          rule: getComputedStyle(node).borderTopWidth};
      });
      expect(box, `${width}`).toEqual({apart: true, inBody: true, aboveFooter: true, atBottom: true, rule: '1px'});
    }
  });
}

test('R11: the header: the heading the header\'s one gap beneath the progress where no badge shows; Premium Services alone reserves the badge\'s room', async ({page}) => {
  await load(page);
  await preview(page);
  const gaps = [];
  for (let i = 0; i < 6; i += 1) {
    const geometry = await wizard(page).evaluate(node => {
      const header = node.querySelector('.dp-modal-header');
      const progress = node.querySelector('.dp-setup-progress').getBoundingClientRect();
      const line = node.querySelector('.dp-modal-title-line').getBoundingClientRect();
      const body = node.querySelector('.dp-setup-body').getBoundingClientRect();
      const slot = node.querySelector('.dp-setup-badge-slot');
      return {premium: Boolean(node.querySelector('.dp-setup-premium')), gap: Math.round(line.top - progress.bottom),
        headerGap: parseFloat(getComputedStyle(header).rowGap), slot: Math.round(slot.getBoundingClientRect().height),
        bodyTop: Math.round(body.top), dialog: Math.round(node.getBoundingClientRect().height)};
    });
    gaps.push(geometry);
    if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
    if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
    await accept(page);
  }
  expect(gaps.length).toBe(6);
  const plain = gaps.filter(entry => !entry.premium);
  const [premium] = gaps.filter(entry => entry.premium);
  expect(plain.length).toBe(5);
  // No phantom slot: the five pages without a badge keep no room for it.
  for (const entry of plain) expect(entry, 'no badge slot room').toMatchObject({slot: 0, gap: entry.headerGap});
  expect(new Set(plain.map(entry => entry.bodyTop)).size).toBe(1);
  // Premium Services: progress, badge, title, each one header gap apart, the body lower by exactly the badge and one gap.
  expect(premium.slot).toBeGreaterThan(0);
  expect(premium.gap).toBe(plain[0].gap + premium.slot + premium.headerGap);
  expect(premium.bodyTop - plain[0].bodyTop).toBe(premium.slot + premium.headerGap);
  // The dialog's own size never changes: the body receives what the header does not take.
  expect(new Set(gaps.map(entry => entry.dialog)).size).toBe(1);
  await end(page);
});

test('R12: en-XA at 320px: taglines, badge, explanations, cards, service rows and both views fit without horizontal overflow; the footer stays put', async ({page}) => {
  await load(page, {width: 320, height: 640});
  expect(await setLocale(page, 'en-XA')).toBe('en-XA');
  await preview(page);
  const check = async label => {
    const fit = await wizard(page).evaluate(node => {
      const dialog = node.getBoundingClientRect();
      const overflowing = [...node.querySelectorAll('.dp-modal-header *, .dp-modal-body *, .dp-modal-footer *')]
        .filter(child => child.getClientRects().length && !child.closest('.dp-setup-progress')
          && (child.getBoundingClientRect().right > dialog.right + 1 || child.getBoundingClientRect().left < dialog.left - 1))
        .map(child => child.className || child.tagName);
      const hint = node.querySelector('.dp-modal-title-hint');
      const footer = node.querySelector('.dp-modal-footer').getBoundingClientRect();
      return {overflowing, hintFits: !hint || hint.hidden || hint.scrollHeight <= hint.clientHeight + 1,
        page: document.documentElement.scrollWidth, footerBottom: Math.round(footer.bottom)};
    });
    expect(fit.overflowing, label).toEqual([]);
    expect(fit.page, label).toBeLessThanOrEqual(320);
    return fit;
  };
  const footers = new Set();
  for (let i = 0; i < 6; i += 1) {
    footers.add((await check(`page ${i + 1}`)).footerBottom);
    if (await wizard(page).locator('.dp-setup-welcome').count()) {
      await wizard(page).locator('[data-setup-language]').click();
      await check('language view');
      await wizard(page).locator('[data-modal-cancel]').click();
    }
    if (await wizard(page).locator('.dp-setup-directory').count()) {
      await wizard(page).locator('[data-setup-browse]').click();
      await expect(wizard(page).locator('.dp-settings-directory-browser')).toBeVisible();
      await check('directory view');
      await wizard(page).locator('[data-modal-cancel]').click();
    }
    if (await wizard(page).locator('.dp-setup-premium').count()) {
      await expect(wizard(page).locator('.dp-setup-optional')).toBeVisible();
      await wizard(page).locator('[data-service="alldebrid"]').click();
      await expect(wizard(page).locator('.dp-setup-provider-surface')).toBeVisible();
      await check('provider view');
      await wizard(page).locator('[data-modal-cancel]').click();
    }
    if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
    if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
    await accept(page);
  }
  expect(footers.size).toBe(1);
  await end(page);
  expect(await setLocale(page, 'en')).toBe('en');
});

test('R13: Arabic (right to left): Welcome\'s language row and the service rows mirror, nothing overflows', async ({page}) => {
  // This account's own language (a page's previewed language is withdrawn when the
  // rerun's Welcome is left for the preview); put back at the end.
  await load(page, {width: 375, height: 740});
  const own = (await call(page, 'GET', '/api/account/locale')).body;
  expect((await call(page, 'PUT', '/api/account/locale', {locale: 'ar'})).status).toBe(200);
  try {
    await load(page, {width: 375, height: 740});
    await expect(page.locator('html')).toHaveAttribute('lang', 'ar');
    await preview(page);
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    const row = await wizard(page).locator('.dp-setup-language-row').evaluate(node => {
      const copy = node.querySelector('.dp-setup-language-copy').getBoundingClientRect();
      const button = node.querySelector('[data-setup-language]').getBoundingClientRect();
      return {buttonAtEnd: button.right <= copy.left + 1 || button.top >= copy.bottom - 1};
    });
    expect(row.buttonAtEnd).toBe(true);
    await previewAtFrom(page);
    const mirrored = await wizard(page).locator('[data-service="usenet"]').evaluate(node =>
      node.querySelector('.dp-setup-service-art').getBoundingClientRect().left >= node.querySelector('.dp-setup-service-copy').getBoundingClientRect().right - 1);
    expect(mirrored).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
    await end(page);
  } finally {
    // This account's own language back, whatever happened above: later cases read it.
    await call(page, 'PUT', '/api/account/locale', {locale: own.preference ?? null});
  }
});

/* From the preview's Welcome on to Premium Services (Server roster). */
async function previewAtFrom(page) {
  for (let i = 0; i < 6 && !(await wizard(page).locator('.dp-setup-premium').count()); i += 1) {
    if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
    await accept(page);
  }
  await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();
}

/* The one main-page composition (.dp-setup-main): a separation row, the
 * centred explanation, the spare room, the page's controls ending near the
 * footer, a separation row. The row is the viewport's spare height: a tenth
 * of the height beyond 560px, up to 20px. Measured, never read from CSS text. */
const expectedRow = height => Math.max(0, Math.min(20, (height - 560) * 0.1));
const PAGE_CLASSES = ['.dp-setup-welcome', '.dp-setup-deployment', '.dp-setup-directory', '.dp-setup-administrator',
  '.dp-setup-premium', '.dp-setup-getting-started'];

for (const [width, height] of [[1280, 900], [375, 740], [375, 560], [320, 640]]) {
  test(`R14: at ${width}x${height} every page shares one composition: row, centred explanation, its controls centred as one group in the rest of the body`, async ({page}) => {
    await load(page, {width, height});
    await preview(page);
    const row = expectedRow(height);
    const seen = [];
    for (let i = 0; i < 6; i += 1) {
      const g = await wizard(page).evaluate(node => {
        const body = node.querySelector('.dp-setup-body');
        const section = body.querySelector('.dp-setup-main');
        const style = getComputedStyle(body);
        const r = element => element.getBoundingClientRect();
        const copy = section.querySelector(':scope > .dp-setup-copy');
        // The page's own content after its explanation (not its room above the group, nor its art layer, R22).
        const controls = [...section.children].filter(child => child !== copy && !child.matches('.dp-setup-room, .dp-setup-art') && child.getClientRects().length);
        const last = controls[controls.length - 1];
        const bodyBottom = r(body).bottom - parseFloat(style.paddingBottom);
        const scrolls = body.scrollHeight > body.clientHeight + 1;
        return {page: section.className, mains: body.querySelectorAll('.dp-setup-main').length,
          top: parseFloat(getComputedStyle(section).marginTop), bottom: parseFloat(getComputedStyle(section).marginBottom),
          centred: [...copy.querySelectorAll('p')].every(p => getComputedStyle(p).textAlign === 'center'),
          controlsLeftAligned: controls.every(child => !child.matches('.dp-setup-steps') || getComputedStyle(child).textAlign !== 'center'),
          gapAfterCopy: r(controls[0]).top - r(copy).bottom,
          lastToSectionEnd: r(section).bottom - r(last).bottom,
          sectionToBody: bodyBottom - r(section).bottom, scrolls,
          // The group's room above (from the explanation) and below (to the page's end).
          above: r(controls[0]).top - parseFloat(getComputedStyle(controls[0]).marginTop) - (copy ? r(copy).bottom : r(section).top),
          below: r(section).bottom - r(last).bottom,
          artLayer: getComputedStyle(section.querySelector('.dp-setup-art')).position};
      });
      seen.push(g.page);
      expect(g.mains, g.page).toBe(1);
      expect(Math.abs(g.top - row), g.page).toBeLessThan(0.6);
      expect(g.bottom, g.page).toBe(0);                     // no bottom row
      expect(g.centred, g.page).toBe(true);
      expect(g.controlsLeftAligned, g.page).toBe(true);
      expect(g.gapAfterCopy, g.page).toBeGreaterThanOrEqual(9.5);
      // The page ends at the body's end; its controls are centred in the room below the explanation
      // (equal space above and below the group), or simply follow it when the page scrolls.
      if (!g.scrolls) {
        expect(Math.abs(g.sectionToBody), g.page).toBeLessThan(1);
        expect(Math.abs(g.above - g.below), `${g.page} above ${g.above} below ${g.below}`).toBeLessThan(1.5);
      }
      else expect(g.above, g.page).toBeLessThan(11);           // the section gap only: no room was made
      // The art is a layer, never a box that takes part in the layout.
      expect(g.artLayer, g.page).toBe('absolute');
      if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
      if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
      await accept(page);
    }
    for (const selector of PAGE_CLASSES) expect(seen.some(name => name.includes(selector.slice(1))), selector).toBe(true);
    await end(page);
  });
}

test('R15: the views of a page stay content-first: no page composition, no rows, starting at the body\'s top', async ({page}) => {
  await load(page);
  await preview(page);
  const check = async label => {
    const g = await wizard(page).evaluate(node => {
      const body = node.querySelector('.dp-setup-body');
      const view = body.querySelector('.dp-setup-language-view, .dp-setup-directory-view, .dp-setup-provider');
      const note = body.querySelector('.dp-setup-preview-note');
      return {mains: body.querySelectorAll('.dp-setup-main').length, margin: getComputedStyle(view).marginTop,
        grow: getComputedStyle(view).flexGrow, top: view.getBoundingClientRect().top - (note ? note.getBoundingClientRect().bottom : body.getBoundingClientRect().top)};
    });
    expect(g.mains, label).toBe(0);
    expect(g.margin, label).toBe('0px');
    expect(g.grow, label).toBe('0');
    expect(g.top, label).toBeLessThan(25);
  };
  await wizard(page).locator('[data-setup-language]').click();
  await check('language');
  await wizard(page).locator('[data-modal-cancel]').click();
  await accept(page);
  await wizard(page).locator('[data-deployment="server"]').click();
  await accept(page);
  await wizard(page).locator('[data-setup-browse]').click();
  await expect(wizard(page).locator('.dp-settings-directory-browser')).toBeVisible();
  await check('directory');
  await wizard(page).locator('[data-modal-cancel]').click();
  await accept(page); await accept(page);
  await wizard(page).locator('[data-service="alldebrid"]').click();
  await expect(wizard(page).locator('.dp-setup-provider-surface')).toBeVisible();
  await check('provider');
  await wizard(page).locator('[data-modal-cancel]').click();
  await end(page);
});

for (const theme of ['dark', 'light']) {
  test(`R16: the header's artwork is a still, hazy starfield behind everything the header holds, quietest beneath each of its contents, clipped by the header (${theme})`, async ({page}) => {
    await load(page, {width: 375, height: 740});
    if (theme === 'light') await page.evaluate(() => document.body.classList.add('light'));
    // Premium Services: the indicator, the badge, the title, the reading and Help all shown.
    await previewAt(page, '.dp-setup-premium');
    const read = () => wizard(page).evaluate(node => {
      const header = node.querySelector('.dp-modal-header');
      const stars = header.querySelector('.dp-setup-stars');
      const style = getComputedStyle(stars);
      const z = element => Number(getComputedStyle(element).zIndex) || 0;
      // A halo: the content's own ::before, a feathered radial of the surface colour, never hit.
      const halo = selector => {
        const before = getComputedStyle(header.querySelector(selector), '::before');
        return before.content !== 'none' && before.backgroundImage.startsWith('radial-gradient') && before.pointerEvents === 'none';
      };
      const s = stars.getBoundingClientRect();
      const h = header.getBoundingClientRect();
      return {signal: header.querySelectorAll('dp-signal-field, .dp-signal-field').length, hidden: stars.getAttribute('aria-hidden'),
        pointer: style.pointerEvents, mask: `${style.maskImage} ${style.webkitMaskImage}`.includes('/icons/dp/setup-stars.svg'),
        still: stars.getAnimations().length === 0 && style.animationName === 'none' && style.transform === 'none',
        opacity: Number(style.opacity),
        behind: z(stars) < z(node.querySelector('.dp-modal-heading')) && z(stars) < z(node.querySelector('.dp-setup-progress')),
        covers: [s.left - h.left, s.right - h.right, s.top - h.top, s.bottom - h.bottom].every(d => Math.abs(d) <= 1.5),
        clipped: getComputedStyle(header).overflow,
        halos: ['.dp-setup-progress', '.dp-setup-badge-slot', '.dp-modal-title-line', '.dp-modal-title-hint', '.dp-modal-header-end'].map(halo),
        pageScroll: document.documentElement.scrollWidth};
    });
    const g = await read();
    expect(g).toMatchObject({signal: 0, hidden: 'true', pointer: 'none', mask: true, still: true, behind: true, covers: true,
      clipped: 'hidden', halos: [true, true, true, true, true]});
    expect(g.opacity).toBeLessThanOrEqual(theme === 'light' ? 0.5 : 0.62);
    expect(g.pageScroll).toBeLessThanOrEqual(375);
    // Where no badge or Help shows, nothing quiets the stars there.
    await accept(page);
    await expect(wizard(page).locator('.dp-setup-getting-started')).toBeVisible();
    expect((await read()).halos).toEqual([true, false, true, true, false]);
    await end(page);
  });
}

/* The header: the badge 14px from the indicator and from the title; the
 * reading takes only its lines; the header's bottom padding is the only space
 * between the reading's last line and the body. Measured on every page. */
for (const [width, height, locale] of [[1280, 900, 'en'], [375, 560, 'en'], [320, 640, 'en-XA']]) {
  test(`R17: at ${width}x${height} (${locale}) the header holds only what it shows: the badge clear of the indicator, the reading its own lines`, async ({page}) => {
    await load(page, {width, height});
    await preview(page);
    if (locale !== 'en') expect(await setLocale(page, locale)).toBe(locale);
    for (let i = 0; i < 6; i += 1) {
      const g = await wizard(page).evaluate(node => {
        const r = element => element.getBoundingClientRect();
        const header = node.querySelector('.dp-modal-header');
        const hint = header.querySelector('.dp-modal-title-hint');
        const range = document.createRange();
        range.selectNodeContents(hint);
        const lines = [...range.getClientRects()];
        const text = {top: Math.min(...lines.map(x => x.top)), bottom: Math.max(...lines.map(x => x.bottom))};
        const badge = header.querySelector('.dp-setup-optional');
        const shown = badge && !badge.hidden;
        return {premium: Boolean(node.querySelector('.dp-setup-premium')),
          toBadge: shown ? r(badge).top - r(header.querySelector('.dp-setup-progress')).bottom : null,
          badgeToTitle: shown ? r(header.querySelector('.dp-modal-title-line')).top - r(badge).bottom : null,
          toTitle: r(header.querySelector('.dp-modal-title-line')).top - r(header.querySelector('.dp-setup-progress')).bottom,
          slot: r(header.querySelector('.dp-setup-badge-slot')).height, headerGap: parseFloat(getComputedStyle(header).rowGap),
          spare: r(hint).height - (text.bottom - text.top),
          // Every line of the reading lies inside its box (its feathered halo, an absolutely placed ::before,
          // reaches past the box by design and is not text).
          clipped: text.top < r(hint).top - 1 || text.bottom > r(hint).bottom + 1,
          toEnd: r(header).bottom - text.bottom, padding: parseFloat(getComputedStyle(header).paddingBottom),
          page: document.documentElement.scrollWidth};
      });
      expect(g.spare, `page ${i + 1}`).toBeLessThan(3);
      expect(g.clipped, `page ${i + 1}`).toBe(false);
      expect(Math.abs(g.toEnd - g.padding), `page ${i + 1}`).toBeLessThan(3);
      expect(g.page, `page ${i + 1}`).toBeLessThanOrEqual(width);
      if (g.premium) {
        expect(g.toBadge).toBeGreaterThanOrEqual(13);
        expect(Math.abs(g.toBadge - g.badgeToTitle)).toBeLessThan(1.5);
      } else {
        // No badge, no room kept for one: the title the header's one gap beneath the indicator.
        expect(g.slot, `page ${i + 1}`).toBe(0);
        expect(Math.abs(g.toTitle - g.headerGap), `page ${i + 1}`).toBeLessThan(1.5);
      }
      if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
      if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
      await accept(page);
    }
    await end(page);
    if (locale !== 'en') expect(await setLocale(page, 'en')).toBe('en');
  });
}

/* Rerun Setup Wizard (My Account) always starts at Welcome. Only the rerun's
 * navigation record is reset; every saved setting stays, and no unsaved draft
 * of an earlier rerun returns. */
async function rerunFromAccount(page) {
  if ((page.viewportSize()?.width || 1440) < 780) await page.locator('#topbar-account-button').click();
  else await page.locator('#sidebar-auth-row .dp-sidebar-profile').click();
  await page.locator('.dp-account-dialog [data-account-setup-rerun]').click();
  await expect(wizard(page)).toBeVisible();
}
// What a rerun must leave as saved. Not the services' live state: other spec
// files own those keys on the shared backend and change them concurrently
// (test_browser_settings_key_ownership.py); that the rerun changed none of
// them is proved by its one write (`sent` below), not by reading theirs.
const saved = async page => {
  const settings = (await call(page, 'GET', '/api/settings')).body;
  return {folder: settings.download_folder, locale: (await call(page, 'GET', '/api/settings/default-locale')).body,
    own: (await call(page, 'GET', '/api/account/locale')).body,
    deployment: await page.evaluate(() => window.downloadPulseAuth.authority.deployment_type),
    initial: (await call(page, 'GET', '/api/setup/state')).body.initial};
};

for (const stop of ['premium', 'getting-started']) {
  test(`R18: a rerun left at ${stop === 'premium' ? 'Premium Services' : 'Getting Started (not finished)'} is not resumed: Rerun Setup Wizard opens at Welcome with every setting as saved and no earlier draft`, async ({page}) => {
    await load(page);
    await call(page, 'DELETE', '/api/setup/rerun');
    const before = await saved(page);
    await rerunFromAccount(page);
    const walk = ['.dp-setup-directory', ...(before.deployment === 'server' ? ['.dp-setup-administrator'] : []),
      '.dp-setup-premium', ...(stop === 'premium' ? [] : ['.dp-setup-getting-started'])];
    for (const next of walk) {
      await accept(page);
      await expect(wizard(page).locator(next)).toBeVisible();
    }
    // Back (which commits nothing) to leave unsaved drafts: a folder typed, a language chosen.
    while (!(await wizard(page).locator('.dp-setup-directory').count())) await wizard(page).locator('[data-modal-action="back"]').click();
    await wizard(page).locator('#dp-setup-download-folder').fill('/synthetic/unsaved-draft');
    await wizard(page).locator('[data-modal-action="back"]').click();
    await wizard(page).locator('[data-setup-language]').click();
    await wizard(page).locator('.dp-language-option[data-value="de"]').click();
    await expect(wizard(page).locator('[data-setup-language]')).toHaveAttribute('data-language', 'de');
    // Left without Close (the page reloaded): the record holds the furthest page reached.
    expect((await call(page, 'GET', '/api/setup/state')).body.rerun.phase).toBe(stop === 'premium' ? 'premium_services' : 'getting_started');
    await load(page);
    const sent = writes(page);
    await rerunFromAccount(page);
    await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
    const total = before.deployment === 'standalone' ? 4 : 5;
    await expect(wizard(page).locator('.dp-setup-progress-step')).toHaveCount(total);
    await expect(wizard(page).locator('.dp-setup-progress-step').first()).toHaveAttribute('aria-current', 'step');
    await expect(wizard(page).locator('.dp-setup-progress-step[data-state="done"]')).toHaveCount(0);
    expect((await call(page, 'GET', '/api/setup/state')).body.rerun).toEqual({phase: 'welcome'});
    // The only write: the rerun's own navigation record. Nothing else changed.
    expect(sent).toEqual(['PUT /api/setup/rerun']);
    expect(await saved(page)).toEqual(before);
    await expect(wizard(page).locator('[data-setup-language]')).toHaveAttribute('data-language', before.locale.configured || before.locale.locale);
    await accept(page);
    await expect(wizard(page).locator('#dp-setup-download-folder')).toHaveValue(before.folder);
    await end(page);
  });
}

test('R19: a Standalone installation\'s rerun also starts at Welcome, with its own four pages and no Administrator page (emulated deployment type)', async ({page}) => {
  await page.route(url => url.pathname === '/app.js', async route => {
    const body = (await (await route.fetch()).text()).replace(/^window\.downloadPulseAuthority=Object\.freeze\((.*)\);$/m,
      (_, json) => `window.downloadPulseAuthority=Object.freeze(${JSON.stringify({...JSON.parse(json), deployment_type: 'standalone'})});`);
    await route.fulfill({status: 200, contentType: 'application/javascript', body});
  });
  await load(page);
  await call(page, 'PUT', '/api/setup/rerun', {phase: 'premium_services'});
  await page.evaluate(() => window.DPSetupWizard.rerun());
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  await expect(wizard(page).locator('.dp-setup-progress-step')).toHaveCount(4);
  await expect(wizard(page).locator('.dp-setup-progress-step[data-state="done"]')).toHaveCount(0);
  for (let i = 0; i < 3; i += 1) await accept(page);
  await expect(wizard(page).locator('.dp-setup-getting-started')).toBeVisible();
  await expect(wizard(page).locator('.dp-setup-administrator')).toHaveCount(0);
  await end(page);
});

/* The footer by flow, from the wizard's own lifecycle fact (initial and not a
 * preview = the installation's mandatory first run): the first page has no
 * Back in any flow; the mandatory first run has no Close on any page (Escape
 * is inert there) and its phone footer reserves two slots; a rerun and the
 * preview keep Close. Initial pages are shown from an emulated record. */
const footer = page => wizard(page).evaluate(node => {
  const shown = selector => { const control = node.querySelector(selector); return Boolean(control && !control.hidden && control.getClientRects().length); };
  const box = node.querySelector('.dp-modal-footer').getBoundingClientRect();
  return {back: shown('[data-modal-action="back"]'), close: shown('[data-modal-cancel]'), accept: shown('[data-modal-accept]'),
    acceptText: node.querySelector('[data-modal-accept]').textContent.trim(), height: Math.round(box.height)};
});

for (const deployment of ['standalone', 'server']) {
  test(`R20: the initial ${deployment} setup is mandatory: Welcome has only Next, later pages Back and Next, the last Back and Finish -- never Close (emulated record)`, async ({page}) => {
    const total = 6;   // both rosters: a Standalone server sets its password (1.0.4)
    for (const [phase, back, label] of [['welcome', false, 'setup.action.next'], ['download_directory', true, 'setup.action.next'],
      ['getting_started', true, 'setup.action.finish']]) {
      await page.unrouteAll({behavior: 'ignoreErrors'});
      await newInstallation(page, {deployment, phase, administrator: deployment === 'server' && phase === 'getting_started' ? 'created' : 'none'});
      await load(page, {width: 375, height: 740});
      await expect(wizard(page).locator('.dp-setup-progress-step')).toHaveCount(total);
      const f = await footer(page);
      expect(f, phase).toMatchObject({back, close: false, accept: true, acceptText: await t(page, label)});
      // Two stacked slots, not three: the first run never shows Close.
      const slots = await wizard(page).evaluate(node => {
        const style = getComputedStyle(node.querySelector('.dp-modal-footer'));
        return parseFloat(style.minBlockSize);
      });
      expect(slots, phase).toBeLessThan(2 * 44 + 10 + 14 + 18 + 1 + 1);
      await page.keyboard.press('Escape');
      await expect(wizard(page)).toBeVisible();
    }
  });
}

test('R21: a rerun and the preview stay dismissible: Close on every page, no Back on their first page, Back after it', async ({page}) => {
  await load(page);
  await rerun(page);
  expect(await footer(page)).toMatchObject({back: false, close: true, accept: true});
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  expect(await footer(page)).toMatchObject({back: true, close: true, accept: true});
  await wizard(page).locator('[data-modal-action="back"]').click();
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  await wizard(page).locator('[data-setup-preview]').click();
  await expect(wizard(page).locator('.dp-setup-preview-note')).toBeVisible();
  expect(await footer(page)).toMatchObject({back: false, close: true, accept: true});
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-deployment')).toBeVisible();
  expect(await footer(page)).toMatchObject({back: true, close: true, accept: true});
  await end(page);
});

test('R22: every page draws its own full-area line art behind its content -- one layer, decoration only -- and the views draw none', async ({page}) => {
  const FILES = {welcome: 'welcome', deployment: 'deployment', download_directory: 'directory', administrator: 'administrator',
    premium_services: 'premium', getting_started: 'getting-started'};
  for (const [width, height] of [[1280, 900], [375, 560]]) {
    await load(page, {width, height});
    await preview(page);
    const seen = [];
    for (let i = 0; i < 6; i += 1) {
      const g = await wizard(page).evaluate(node => {
        const r = element => element.getBoundingClientRect();
        const body = node.querySelector('.dp-setup-body');
        const section = body.querySelector('.dp-setup-main');
        const arts = section.querySelectorAll(':scope > .dp-setup-art');
        const art = arts[0];
        const style = getComputedStyle(art);
        const room = section.querySelector(':scope > .dp-setup-room');
        return {count: arts.length, page: art.dataset.art, hidden: art.getAttribute('aria-hidden'), pointer: style.pointerEvents,
          position: style.position, z: style.zIndex, display: style.display, mask: style.maskImage || style.webkitMaskImage,
          isolated: getComputedStyle(section).isolation, opacity: Number(style.opacity),
          // It spans the body's full width and reaches the body's padding edge above the page (in the
          // preview its development note stands above that; a real flow is measured below).
          spans: Math.abs(r(art).width - r(body).width) < 1.5
            && Math.abs(r(art).top - (r(section).top - parseFloat(getComputedStyle(section).marginTop) - parseFloat(getComputedStyle(body).paddingTop))) < 1.5,
          diffusion: getComputedStyle(body).backgroundImage.split('radial-gradient').length - 1,
          roomDraws: getComputedStyle(room, '::before').content,
          halo: getComputedStyle(section.querySelector(':scope > .dp-setup-copy') || room.nextElementSibling).backgroundImage};
      });
      seen.push(g.page);
      expect(g, g.page).toMatchObject({count: 1, hidden: 'true', pointer: 'none', position: 'absolute', z: '-1', display: 'block',
        isolated: 'isolate', spans: true, diffusion: 2, roomDraws: 'none'});
      expect(g.mask, g.page).toContain(`setup-art-${FILES[g.page]}.svg`);
      expect(g.opacity, g.page).toBeCloseTo(0.291, 3);            // the quieter art (23e53b8e)
      expect(g.halo, g.page).toContain('radial-gradient');      // the page's content quiets the art beneath it
      if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
      if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
      await accept(page);
    }
    expect(seen).toEqual(['welcome', 'deployment', 'download_directory', 'administrator', 'premium_services', 'getting_started']);
    await end(page);
  }
  // In a real flow (a rerun) the art is the body's own box.
  await load(page);
  await rerun(page);
  const box = await wizard(page).evaluate(node => {
    const r = element => { const b = element.getBoundingClientRect(); return [b.left, b.top, b.width, b.height].map(Math.round); };
    return {art: r(node.querySelector('.dp-setup-art')), body: r(node.querySelector('.dp-setup-body'))};
  });
  expect(box.art).toEqual(box.body);
  await end(page);
  // A page's views draw none.
  await preview(page);
  await wizard(page).locator('[data-setup-language]').click();
  await expect(wizard(page).locator('.dp-setup-language-view')).toBeVisible();
  await expect(wizard(page).locator('.dp-setup-art')).toHaveCount(0);
  await end(page);
});

test('R23: the art takes no part in the layout: without it every control is where it was and nothing scrolls differently', async ({page}) => {
  for (const [width, height] of [[1280, 900], [375, 560]]) {
    await load(page, {width, height});
    await preview(page);
    for (let i = 0; i < 6; i += 1) {
      const same = await wizard(page).evaluate(node => {
        const body = node.querySelector('.dp-setup-body');
        const read = () => ({scroll: body.scrollHeight, boxes: [...body.querySelectorAll('.dp-setup-main *')].filter(element => !element.closest('.dp-setup-art'))
          .map(element => { const b = element.getBoundingClientRect(); return [b.left, b.top, b.width, b.height].map(Math.round).join(','); })});
        const art = body.querySelector('.dp-setup-art');
        const before = read();
        art.remove();
        const after = read();
        body.querySelector('.dp-setup-main').prepend(art);
        return JSON.stringify(before) === JSON.stringify(after);
      });
      expect(same, `page ${i + 1}`).toBe(true);
      if (await wizard(page).locator('.dp-setup-deployment').count()) await wizard(page).locator('[data-deployment="server"]').click();
      if (await wizard(page).locator('.dp-setup-getting-started').count()) break;
      await accept(page);
    }
    await end(page);
  }
});

test('R29: a rerun\'s Administrator guidance reads centred above Open Users & Access', async ({page}) => {
  await load(page);
  if (await page.evaluate(() => window.downloadPulseAuth.authority.deployment_type) !== 'server') return;
  await rerun(page);
  await accept(page); await accept(page);
  await expect(wizard(page).locator('[data-setup-users]')).toBeVisible();
  const g = await wizard(page).evaluate(node => {
    const hint = node.querySelector('.dp-setup-administrator > .dp-setup-hint');
    const button = node.querySelector('[data-setup-users]').getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(hint);
    const lines = [...range.getClientRects()];
    const centre = rect => (rect.left + rect.right) / 2;
    return {align: getComputedStyle(hint).textAlign, key: hint.dataset.i18n,
      offsets: lines.map(line => Math.abs(centre(line) - centre(button))), above: hint.getBoundingClientRect().bottom <= button.top + 1};
  });
  expect(g.align).toBe('center');
  expect(g.key).toBe('setup.administrator.oidc');
  expect(g.above).toBe(true);
  for (const offset of g.offsets) expect(offset).toBeLessThan(2);
  await end(page);
});

test('R24: Getting Started\'s steps: a list of three, each its number in a rail-coloured circle, its title on its own line, its words beneath, indented farther than the title on every line, in the reading direction', async ({page}) => {
  const read = () => wizard(page).locator('.dp-setup-steps').evaluate(list => {
    const r = element => element.getBoundingClientRect();
    const rtl = getComputedStyle(list).direction === 'rtl';
    // A distance from the step's start edge (left, or right when right to left).
    const from = (edge, rect) => rtl ? edge.right - rect.right : rect.left - edge.left;
    return {role: list.getAttribute('role'), tag: list.tagName, marker: getComputedStyle(list).listStyleType, rtl,
      steps: [...list.children].map((item, index) => {
        const circle = getComputedStyle(item, '::before');
        const title = item.querySelector(':scope > b');
        const range = document.createRange();
        range.setStartAfter(title);
        range.setEndAfter(item.lastChild);
        // Each line of the words: its start (a line of mixed directions has several fragments).
        const lines = {};
        for (const rect of [...range.getClientRects()].filter(rect => rect.width)) {
          const key = Math.round(rect.top);
          lines[key] = Math.min(lines[key] ?? Infinity, from(r(item), rect));
        }
        const starts = Object.values(lines);
        return {number: circle.content, round: circle.borderRadius, width: parseFloat(circle.width),
          circleAt: circle.insetInlineStart, rail: circle.backgroundImage.includes('gradient'),
          titleBlock: getComputedStyle(title).display, titleAt: Math.round(from(r(item), r(title))),
          bodyBelow: [...range.getClientRects()].filter(rect => rect.width).every(rect => rect.top >= r(title).bottom - 1),
          lines: starts.length, indents: [...new Set(starts.map(start => Math.round(start - from(r(item), r(title)))))],
          overflow: item.scrollWidth > item.clientWidth + 1, index};
      }),
      gaps: [...list.children].slice(1).map((item, index) => Math.round(r(item).top - r(list.children[index]).bottom))};
  });
  const check = (g, label) => {
    expect(g.tag).toBe('OL');
    expect(g.role).toBe('list');
    expect(g.marker).toBe('none');
    expect(g.gaps, label).toEqual([14, 14]);
    expect(g.steps.map(step => step.number)).toEqual(['counter(dp-setup-step)', 'counter(dp-setup-step)', 'counter(dp-setup-step)']);
    for (const step of g.steps) {
      // The circle at the step's start, the title 40px in, every line of the words 16px farther.
      expect(step, label).toMatchObject({round: '50%', rail: true, circleAt: '0px', titleBlock: 'block', titleAt: 40,
        bodyBelow: true, indents: [16], overflow: false});
      expect(step.lines, label).toBeGreaterThan(1);
      expect(step.width).toBe(26);
    }
  };
  for (const [width, height] of [[1280, 900], [375, 740], [320, 640]]) {
    await load(page, {width, height});
    await previewAt(page, '.dp-setup-getting-started');
    const g = await read();
    expect(g.rtl).toBe(false);
    check(g, `${width}`);
    await expect(wizard(page).locator('[data-modal-accept]')).toHaveText(await t(page, 'setup.action.finish'));
    await end(page);
  }
  // Right to left: the same indent, from the right.
  const own = (await call(page, 'GET', '/api/account/locale')).body;
  expect((await call(page, 'PUT', '/api/account/locale', {locale: 'ar'})).status).toBe(200);
  try {
    await load(page, {width: 375, height: 740});
    await previewAt(page, '.dp-setup-getting-started');
    const g = await read();
    expect(g.rtl).toBe(true);
    check(g, 'ar 375');
    await end(page);
  } finally {
    await call(page, 'PUT', '/api/account/locale', {locale: own.preference ?? null});
  }
});

test('R25: the header artwork is unrotated and stays behind and inside the header', async ({page}) => {
  await load(page, {width: 320, height: 640});
  await rerun(page);
  const g = await wizard(page).evaluate(node => {
    const header = node.querySelector('.dp-modal-header');
    const stars = header.querySelector('.dp-setup-stars');
    const transform = getComputedStyle(stars).transform;
    const matrix = new DOMMatrixReadOnly(transform === 'none' ? undefined : transform);
    const angle = Math.round(Math.atan2(matrix.b, matrix.a) * 180 / Math.PI);
    return {angle, overflow: getComputedStyle(header).overflow, page: document.documentElement.scrollWidth,
      progressOnTop: document.elementFromPoint(...(() => { const b = header.querySelector('.dp-setup-progress-bubble').getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; })())?.closest('.dp-setup-progress') !== null};
  });
  expect(g).toEqual({angle: 0, overflow: 'hidden', page: 320, progressOnTop: true});
  await end(page);
});

/* Premium Services' Help: the Settings card's own chip and topic, in the header's lower inline end, on that page alone. */
async function settingsPremiumHelp(page) {
  await page.evaluate(() => window.nav(document.querySelector('#sidebar .nav-item[data-view="settings"]')));
  const chip = page.locator('#view-settings .dp-settings-debrid-services > .card-header [data-settings-help="premium-services"]').first();
  await expect(chip).toBeAttached();
  const label = await chip.getAttribute('aria-label');
  await chip.evaluate(node => node.click());
  const dialog = page.locator('.dp-settings-help-dialog');
  await expect(dialog).toBeVisible();
  const read = {label, title: await dialog.locator('.dp-modal-title').textContent(), keys: await helpKeys(page)};
  await dialog.locator('[data-modal-cancel]').click();
  await expect(dialog).toHaveCount(0);
  return read;
}
const helpChip = page => wizard(page).locator('.dp-modal-header .dp-setup-help [data-settings-help="premium-services"]');
// The catalog keys an open Help topic says (each part keeps its key).
const helpKeys = page => page.locator('.dp-settings-help-dialog .dp-modal-body [data-i18n]').evaluateAll(nodes => nodes.map(node => node.dataset.i18n));
// Read in the wizard, Premium Services' Help explains the wizard; on Settings, its cards.
const WIZARD_PREMIUM = ['help.topic.premium_services.wizard.intro', 'help.topic.premium_services.wizard.optional',
  'help.topic.heading.setting_up_service', 'help.topic.premium_services.wizard.open_service', 'help.topic.premium_services.wizard.connect_ways',
  'help.topic.premium_services.wizard.save_cancel', 'help.topic.premium_services.wizard.immediate', 'help.topic.premium_services.wizard.test',
  'help.topic.premium_services.wizard.service_help', 'help.topic.heading.later', 'help.topic.premium_services.wizard.later'];
// What a topic read in the wizard never says: a Settings card's or another Settings page's controls.
const SETTINGS_ONLY = /^help\.topic\.(premium_services\.(intro|each_card|usenet|related)\.|shared\.(behavior_shared_every|maximum_concurrent_downloads)$|[a-z]+\.additional_settings\.|usenet\.downloads_recovery\.behavior_shared_every$|usenet\.nzbs_premium_services\.torbox_premiumize_can\.provider_additional_settings_shown$|(alldebrid|debridlink|premiumize)\.connecting\.)|^help\.topic\.heading\.(each_card|shared_settings|additional_settings|related)$/;

test('R26: Premium Services has the Settings card\'s own Help in its header, read in the wizard: the wizard\'s guidance there and the cards\' on Settings; keyboard-reachable; on that page and each service\'s view only', async ({page}) => {
  await load(page);
  const settings = await settingsPremiumHelp(page);
  // On Settings: the cards' guidance, unchanged, and none of the wizard's.
  expect(settings.keys).toEqual(expect.arrayContaining(['help.topic.premium_services.intro.premium_services', 'help.topic.premium_services.each_card.enable_decides_whether']));
  expect(settings.keys.filter(key => WIZARD_PREMIUM.includes(key))).toEqual([]);
  await page.evaluate(() => window.nav(document.querySelector('#sidebar .nav-item[data-view="dashboard"]')));
  await previewAt(page, '.dp-setup-premium');
  await expect(helpChip(page)).toBeVisible();
  await expect(helpChip(page)).toHaveAttribute('aria-label', settings.label);
  await helpChip(page).focus();
  await page.keyboard.press('Enter');
  const dialog = page.locator('.dp-settings-help-dialog');
  await expect(dialog).toBeVisible();
  expect(await dialog.locator('.dp-modal-title').textContent()).toBe(settings.title);
  // In the wizard: exactly the wizard's guidance, in order, and nothing of a Settings card.
  expect(await helpKeys(page)).toEqual(WIZARD_PREMIUM);
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(helpChip(page)).toBeFocused();
  await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();      // the wizard stays where it was
  // A service's view has that service's own Help instead (R31); the list's returns with the list.
  await wizard(page).locator('[data-service="alldebrid"]').click();
  await expect(wizard(page).locator('.dp-setup-provider-surface')).toBeVisible();
  await expect(helpChip(page)).toHaveCount(0);
  await expect(wizard(page).locator('.dp-modal-header .dp-setup-help [data-settings-help="alldebrid"]')).toBeVisible();
  await wizard(page).locator('[data-modal-cancel]').click();
  await expect(helpChip(page)).toBeVisible();
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-getting-started')).toBeVisible();
  await expect(wizard(page).locator('.dp-modal-header .dp-setup-help')).toBeHidden();
  await end(page);
  // A rerun's Premium Services has it too.
  await rerun(page);
  for (let i = 0; i < 4 && !(await wizard(page).locator('.dp-setup-premium').count()); i += 1) {
    await accept(page);
    await page.waitForTimeout(150);
  }
  await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();
  await expect(helpChip(page)).toBeVisible();
  // An open topic is re-said in place when the language changes.
  await helpChip(page).click();
  await expect(dialog).toBeVisible();
  expect(await setLocale(page, 'en-XA')).toBe('en-XA');
  const said = dialog.locator('[data-i18n="help.topic.premium_services.wizard.optional"]');
  await expect(said).toHaveText(await t(page, 'help.topic.premium_services.wizard.optional'));
  expect(await setLocale(page, 'en')).toBe('en');
  await page.keyboard.press('Escape');
  await end(page);
});

/* Each service's view: its own Settings topic, read in the wizard, in the header's end -- opening and
 * closing it changes nothing: the view, its unsaved field, no write. */
const SERVICES = [['usenet', 'Usenet', 'help.topic.heading.usenet'], ['alldebrid', 'AllDebrid', 'help.topic.alldebrid.title'],
  ['debridlink', 'Debrid-Link', 'help.topic.debridlink.title'], ['premiumize', 'Premiumize', 'help.topic.premiumize.title'],
  ['realdebrid', 'Real-Debrid', 'help.topic.realdebrid.title'], ['torbox', 'TorBox', 'help.topic.torbox.title']];
const KEYED = ['alldebrid', 'debridlink', 'premiumize'];

test('R31: each service\'s view has that service\'s own Help: its Settings topic, saying only what the wizard offers; opening it keeps the view, its unsaved key and every setting', async ({page}) => {
  await load(page);
  await previewAt(page, '.dp-setup-premium');
  const sent = writes(page);
  const dialog = page.locator('.dp-settings-help-dialog');
  for (const [id, name, titleKey] of SERVICES) {
    await wizard(page).locator(`[data-service="${id}"]`).click();
    await expect(wizard(page).locator('.dp-setup-provider-surface')).toBeVisible();
    const chip = wizard(page).locator(`.dp-modal-header .dp-setup-help [data-settings-help="${id}"]`);
    await expect(chip).toBeVisible();
    await expect(chip).toHaveAttribute('aria-label', await t(page, 'settings.help_chip', {subject: name}));
    const field = wizard(page).locator('.dp-setup-provider input[type="password"]').first();
    if (KEYED.includes(id)) await field.fill('unsaved-draft-key');
    const before = sent.length;
    await chip.focus();
    await page.keyboard.press('Enter');
    await expect(dialog).toBeVisible();
    await expect(dialog.locator('.dp-modal-title')).toHaveText(await t(page, titleKey));
    const keys = await helpKeys(page);
    expect(keys.filter(key => SETTINGS_ONLY.test(key)), id).toEqual([]);
    if (KEYED.includes(id)) expect(keys, id).toEqual(expect.arrayContaining(['help.topic.shared.wizard.paste_api_key', 'help.topic.shared.wizard.test_saved_key']));
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(chip).toBeFocused();
    await expect(wizard(page).locator(`.dp-setup-provider[data-provider="${id}"]`)).toBeVisible();
    if (KEYED.includes(id)) await expect(field).toHaveValue('unsaved-draft-key');
    expect(sent.slice(before), id).toEqual([]);
    await wizard(page).locator('[data-modal-cancel]').click();
    await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();
  }
  // On Settings the same topics still explain the cards: a card's key is saved on leaving the field.
  const settingsKeys = await page.evaluate(() => {
    const handle = window.DPSettingsHelp.open('alldebrid');
    const keys = [...document.querySelectorAll('.dp-settings-help-dialog .dp-modal-body [data-i18n]')].map(node => node.dataset.i18n);
    handle?.close?.();
    return keys;
  });
  expect(settingsKeys).toEqual(expect.arrayContaining(['help.topic.alldebrid.connecting.paste_api_key', 'help.topic.alldebrid.connecting.test_checks_key']));
  expect(settingsKeys).not.toContain('help.topic.shared.wizard.paste_api_key');
  await page.keyboard.press('Escape');
  await end(page);
});

test('R27: the initial setup\'s Premium Services has the same Help (emulated record)', async ({page}) => {
  await newInstallation(page, {deployment: 'standalone', phase: 'premium_services'});
  await load(page);
  await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();
  await helpChip(page).click();
  await expect(page.locator('.dp-settings-help-dialog')).toBeVisible();
  await page.locator('.dp-settings-help-dialog [data-modal-cancel]').click();
  await expect(wizard(page)).toBeVisible();
});

for (const [width, height] of [[1280, 900], [375, 740], [320, 640]]) {
  test(`R28: at ${width}px the Help sits at the header's lower inline end, clear of the title, reading, badge and indicator`, async ({page}) => {
    await load(page, {width, height});
    await previewAt(page, '.dp-setup-premium');
    const g = await wizard(page).evaluate(node => {
      const r = element => element.getBoundingClientRect();
      const header = node.querySelector('.dp-modal-header');
      const chip = r(header.querySelector('.dp-setup-help button'));
      const hint = header.querySelector('.dp-modal-title-hint');
      const range = document.createRange();
      range.selectNodeContents(hint);
      const lines = [...range.getClientRects()];
      const clear = box => chip.right <= box.left || chip.left >= box.right || chip.bottom <= box.top || chip.top >= box.bottom;
      return {inside: chip.left >= r(header).left && chip.right <= r(header).right && chip.bottom <= r(header).bottom,
        lowerEnd: chip.right > r(header).right - 40 && chip.bottom > r(header).bottom - 40,
        clearOfText: lines.every(clear) && clear(r(header.querySelector('.dp-modal-title-line'))),
        clearOfTop: clear(r(header.querySelector('.dp-setup-progress'))) && clear(r(header.querySelector('.dp-setup-optional'))),
        page: document.documentElement.scrollWidth};
    });
    expect(g).toEqual({inside: true, lowerEnd: true, clearOfText: true, clearOfTop: true, page: width});
    await end(page);
  });
}

/* A turn of the body, read while it moves: the slide's direction, its still copy (inert, hidden, carrying none of
 * the body's environment), and that every sliding animation's target is the body's content or that copy -- never
 * the header, the indicator or the footer. Then it settles: no copy left. */
async function turn(page, act) {
  await act();
  const handle = await page.waitForFunction(() => {
    const body = document.querySelector('.dp-setup-dialog .dp-setup-body.dp-motion-surface');
    const still = document.querySelector('.dp-setup-dialog .dp-motion-still');
    if (!body || !still) return null;
    const sliding = document.getAnimations().filter(animation => animation.effect?.getKeyframes?.().some(frame => String(frame.transform || '').includes('translateX')));
    const leave = still.firstElementChild?.getAnimations()[0]?.effect.getKeyframes().at(-1).transform || '';
    return {direction: body.dataset.dpMotionDirection, background: getComputedStyle(still).backgroundImage,
      hidden: still.getAttribute('aria-hidden'), inert: still.inert,
      onlyBody: sliding.length > 0 && sliding.every(animation => body.contains(animation.effect.target) || still.contains(animation.effect.target)),
      leaves: Math.sign(parseFloat((leave.match(/translateX\((-?[\d.]+)px\)/) || [0, 0])[1])),
      page: document.documentElement.scrollWidth <= window.innerWidth};
  }, null, {polling: 'raf'});
  const read = await handle.jsonValue();
  await expect(wizard(page).locator('.dp-motion-still')).toHaveCount(0);
  await expect(page.locator('.dp-setup-dialog .dp-setup-body.dp-motion-surface')).toHaveCount(0);
  return read;
}
const forward = {direction: 'forward', background: 'none', hidden: 'true', inert: true, onlyBody: true, leaves: -1, page: true};
const backward = {...forward, direction: 'backward', leaves: 1};

test('R30: page turns slide the body only: Next forward, Back backward, a view or a service in forward and out backward; focus returns; a quick second turn ends the first', async ({page}) => {
  await load(page, {motion: true});
  await preview(page);
  expect(await turn(page, () => accept(page))).toEqual(forward);
  await expect(wizard(page).locator('.dp-setup-deployment')).toBeVisible();
  expect(await turn(page, () => wizard(page).locator('[data-modal-action="back"]').click())).toEqual(backward);
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  // Welcome's language list: a view in, then out, with focus back on its opener.
  expect(await turn(page, () => wizard(page).locator('[data-setup-language]').click())).toEqual(forward);
  await expect(wizard(page).locator('.dp-setup-language-view')).toBeVisible();
  expect(await turn(page, () => wizard(page).locator('[data-modal-cancel]').click())).toEqual(backward);
  await expect(wizard(page).locator('[data-setup-language]')).toBeFocused();
  // Two turns at once: the second ends the first, and one page is left, with no copy.
  await turn(page, () => accept(page));
  await turn(page, () => accept(page));
  await expect(wizard(page).locator('.dp-setup-directory')).toBeVisible();
  await page.evaluate(() => { const back = document.querySelector('.dp-setup-dialog [data-modal-action="back"]'); back.click(); back.click(); });
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  await expect(wizard(page).locator('.dp-motion-still')).toHaveCount(0);
  await expect(wizard(page).locator('.dp-setup-body > .dp-setup-main')).toHaveCount(1);
  // A service's view: in forward, Cancel out backward (walked there without motion).
  await page.emulateMedia({reducedMotion: 'reduce'});
  await previewAtFrom(page);
  await page.emulateMedia({reducedMotion: 'no-preference'});
  expect(await turn(page, () => wizard(page).locator('[data-service="alldebrid"]').click())).toEqual(forward);
  await expect(wizard(page).locator('.dp-setup-provider-surface')).toBeVisible();
  expect(await turn(page, () => wizard(page).locator('[data-modal-cancel]').click())).toEqual(backward);
  await expect(wizard(page).locator('.dp-setup-premium')).toBeVisible();
  await end(page);
});

test('R32: right to left, the turns mirror (forward leaves toward the right); with reduced motion a turn is immediate, with no slide', async ({page}) => {
  await load(page, {width: 375, height: 740});
  const own = (await call(page, 'GET', '/api/account/locale')).body;
  expect((await call(page, 'PUT', '/api/account/locale', {locale: 'ar'})).status).toBe(200);
  try {
    await load(page, {width: 375, height: 740, motion: true});
    await preview(page);
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    expect(await turn(page, () => accept(page))).toEqual({...forward, leaves: 1});
    expect(await turn(page, () => wizard(page).locator('[data-modal-action="back"]').click())).toEqual({...backward, leaves: -1});
    await end(page);
  } finally {
    // This account's own language back, whatever happened above: later cases read it.
    await call(page, 'PUT', '/api/account/locale', {locale: own.preference ?? null});
  }
  await page.emulateMedia({reducedMotion: 'reduce'});
  await load(page, {width: 375, height: 740});
  await preview(page);
  await page.evaluate(() => {
    window.__dpSlid = false;
    new MutationObserver(() => { if (document.querySelector('.dp-setup-dialog .dp-motion-still, .dp-setup-dialog .dp-motion-surface')) window.__dpSlid = true; })
      .observe(document.querySelector('.dp-setup-dialog'), {subtree: true, childList: true, attributes: true});
  });
  await accept(page);
  await expect(wizard(page).locator('.dp-setup-deployment')).toBeVisible();
  await wizard(page).locator('[data-modal-action="back"]').click();
  await expect(wizard(page).locator('.dp-setup-welcome')).toBeVisible();
  expect(await page.evaluate(() => window.__dpSlid)).toBe(false);
  await end(page);
});
