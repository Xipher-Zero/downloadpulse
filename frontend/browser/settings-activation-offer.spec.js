const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');
const { settingsAtRest } = require('./settings-at-rest');

/* A premium service just saved and proven while it is switched off is offered
 * its activation, once for each explicit action that proved it. Everything the
 * server says is served here and held in one place (``held``): no provider is
 * contacted and nothing is stored. */

const IDS = ['alldebrid', 'debridlink', 'premiumize', 'realdebrid', 'torbox', 'usenet'];

async function prepare(page, states = {}) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  const live = await page.request.get('/api/settings').then(response => response.json());
  const held = {...live, integrations: {...live.integrations}};
  for (const id of IDS) {
    held.integrations[id] = {...live.integrations[id], enabled: false, configured: true, verified: false,
      verified_configuration: 'saved-1', ...(states[id] || {})};
  }
  const seen = {held, writes: [], tests: 0, onTest: null, onPatch: null};
  const projection = id => ({integration_id: id, integration: held.integrations[id]});
  await page.route(url => url.pathname === '/api/settings', route =>
    (route.request().method() === 'GET' ? route.fulfill({json: held}) : route.fallback()));
  await page.route(url => /^\/api\/(settings\/validate-\w+|usenet\/test)$/.test(url.pathname), async route => {
    const path = new URL(route.request().url()).pathname;
    const id = path.endsWith('/usenet/test') ? 'usenet' : path.split('validate-')[1];
    seen.tests += 1;
    const refused = await seen.onTest?.(id);
    if (refused) return route.fulfill({status: 502, json: {detail: refused}});
    held.integrations[id] = {...held.integrations[id], verified: true};
    return route.fulfill({json: {ok: true, tested: 1, passed: 1, failed: 0, servers: [], username: 'synthetic', ...projection(id)}});
  });
  await page.route(url => /^\/api\/integrations\/\w+\/configuration$/.test(url.pathname), route => {
    const id = new URL(route.request().url()).pathname.split('/')[3], body = route.request().postDataJSON();
    seen.writes.push({id, body});
    const refused = seen.onPatch?.(id, body);
    // The server's own fence: the write is for the configuration it names.
    if (body.verified_configuration && body.verified_configuration !== held.integrations[id].verified_configuration) {
      return route.fulfill({status: 412, json: {detail: 'synthetic: another configuration'}});
    }
    if (refused) return route.fulfill({status: 409, json: {detail: refused}});
    const next = {...held.integrations[id]};
    if (body.enabled !== undefined) next.enabled = body.enabled;
    if (body.options) next.verified = !!seen.provesSave;
    held.integrations[id] = next;
    return route.fulfill({json: {ok: true, ...next}});
  });
  await page.goto('/');
  await services(page);
  return seen;
}
async function services(page) {
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await motionSettled(page, '#content');
  await page.locator('#view-settings [data-tab="sources"]:not(.dp-motion-still *)').click();
  await settingsAtRest(page);
}
const card = (page, id) => page.locator(`#view-settings .dp-settings-provider-card--${id}`);
const press = (page, id) => card(page, id).locator(`button[data-action="test-${id}"]`).first().click();
const offer = page => page.locator('.dp-modal-dialog', {hasText: 'Connection verified'});
const toggle = (page, id) => card(page, id).locator(`[data-integration-enabled="${id}"]`);

test('a passing Test of a switched-off service offers activation; Activate is the card\'s own Enable', async ({page}) => {
  const seen = await prepare(page);
  await press(page, 'alldebrid');
  await expect(offer(page)).toBeVisible();
  await expect(offer(page)).toContainText('Your premium service is configured and ready to use. Activate it now?');
  await expect(offer(page).locator('.dp-modal-footer button')).toHaveText(['Not now', 'Activate']);
  expect(seen.writes).toEqual([]);
  if (process.env.DP_EVIDENCE_DIR) await page.screenshot({path: `${process.env.DP_EVIDENCE_DIR}/activation-offer.png`});
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect.poll(() => seen.writes).toEqual([{id: 'alldebrid', body: {enabled: true, verified_configuration: 'saved-1'}}]);
  await expect(toggle(page, 'alldebrid')).toBeChecked();
  await expect(offer(page)).toHaveCount(0);
  // On already: a further passing Test asks nothing.
  await press(page, 'alldebrid');
  await expect.poll(() => seen.tests).toBe(2);
  await expect(page.locator('.toast').last()).toContainText('synthetic');
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
});

test('Not now changes nothing and is not asked again until the next explicit Test', async ({page}) => {
  const seen = await prepare(page, {alldebrid: {verified: true}});
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);           // verified and off, only drawn
  await press(page, 'alldebrid');
  await offer(page).getByRole('button', {name: 'Not now'}).click();
  await expect(offer(page)).toHaveCount(0);
  await page.locator('#sidebar .nav-item[data-view="torrents"]').click();
  await motionSettled(page, '#content');
  await services(page);                                                     // drawn afresh
  await page.evaluate(() => window.DPI18n.setLocale('de'));
  await page.evaluate(() => window.DPI18n.setLocale('en'));
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  expect(seen.writes).toEqual([]);
  await expect(toggle(page, 'alldebrid')).not.toBeChecked();
  await press(page, 'alldebrid');
  await expect(offer(page)).toBeVisible();
});

test('a failed Test, and a proof that is not of what is saved, offer nothing', async ({page}) => {
  const seen = await prepare(page);
  seen.onTest = () => 'synthetic refusal';
  await press(page, 'premiumize');
  await expect(page.locator('.toast').last()).toContainText('synthetic refusal');
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  // The saved key passes, but a new one is typed before the answer: what was
  // proven is no longer what the card shows.
  let answer;
  seen.onTest = () => new Promise(resolve => { answer = () => resolve(null); });
  await card(page, 'premiumize').locator('.dp-settings-disclosure').click();
  await press(page, 'premiumize');
  await expect.poll(() => seen.tests).toBe(2);
  await card(page, 'premiumize').locator('[data-setting="premiumize_api_key"]').fill('synthetic-draft-0001');
  answer();
  await expect(page.locator('.toast', {hasText: 'Premiumize'}).last()).toBeVisible();
  await expect(card(page, 'premiumize').locator('button[data-action="test-premiumize"]').first()).toBeEnabled();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
});

test('a saved key the server accepts as verified offers it once', async ({page}) => {
  const seen = await prepare(page);
  seen.provesSave = true;
  await card(page, 'alldebrid').locator('.dp-settings-disclosure').click();
  const field = card(page, 'alldebrid').locator('[data-setting="alldebrid_api_key"]');
  await field.fill('synthetic-key-0002');
  await field.press('Tab');
  await expect(offer(page)).toBeVisible();
  await expect(offer(page)).toHaveCount(1);
  await page.keyboard.press('Escape');
  await expect(offer(page)).toHaveCount(0);
  expect(seen.writes.filter(write => 'enabled' in write.body)).toEqual([]);
});

test('Activate checks again: a service changed meanwhile is not switched on, one switched on meanwhile is left', async ({page}) => {
  const seen = await prepare(page);
  await press(page, 'alldebrid');
  await expect(offer(page)).toBeVisible();
  seen.held.integrations.alldebrid = {...seen.held.integrations.alldebrid, verified: false};
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect(page.locator('.toast').last()).toContainText('it was not activated');
  expect(seen.writes).toEqual([]);
  // Replaced by ANOTHER verified, switched-off configuration: seen when the state is read again ...
  await press(page, 'torbox');
  await expect(offer(page)).toBeVisible();
  seen.held.integrations.torbox = {...seen.held.integrations.torbox, verified_configuration: 'saved-2'};
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect(page.locator('.toast').last()).toContainText('it was not activated');
  expect(seen.writes).toEqual([]);
  // ... or only after that read, as the write arrives: the server refuses it.
  seen.onPatch = id => { seen.held.integrations[id] = {...seen.held.integrations[id], verified_configuration: 'saved-3'}; };
  await press(page, 'realdebrid');
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect.poll(() => seen.writes.length).toBe(1);
  await expect(page.locator('.toast').last()).toContainText('it was not activated');
  await expect(toggle(page, 'realdebrid')).not.toBeChecked();
  expect(seen.held.integrations.realdebrid.enabled).toBe(false);
  seen.onPatch = null;
  seen.writes.length = 0;
  await press(page, 'debridlink');
  await expect(offer(page)).toBeVisible();
  seen.held.integrations.debridlink = {...seen.held.integrations.debridlink, enabled: true};
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect(toggle(page, 'debridlink')).toBeChecked();
  expect(seen.writes).toEqual([]);
  // A refused activation says so and leaves the switch where the server has it.
  seen.onPatch = () => 'synthetic activation refusal';
  await press(page, 'premiumize');
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect(page.locator('.toast').last()).toContainText('synthetic activation refusal');
  await expect(toggle(page, 'premiumize')).not.toBeChecked();
});

test('a device account and Usenet offer it the same way', async ({page}) => {
  const seen = await prepare(page);
  for (const id of ['realdebrid', 'usenet']) {
    await press(page, id);
    await expect(offer(page), id).toBeVisible();
    await offer(page).getByRole('button', {name: 'Activate'}).click();
    await expect(toggle(page, id), id).toBeChecked();
  }
  // The switch shows the answer before the request arrives, so the writes are waited for.
  await expect.poll(() => seen.writes).toEqual([{id: 'realdebrid', body: {enabled: true, verified_configuration: 'saved-1'}}, {id: 'usenet', body: {enabled: true, verified_configuration: 'saved-1'}}]);
});

test('connecting a device account offers nothing: the server switches on what it proved', async ({page}) => {
  test.slow();
  const seen = await prepare(page, {torbox: {configured: false}});
  await page.route(url => url.pathname === '/api/integrations/torbox/authorization', route => route.fulfill({json: {
    state: 'pending', user_code: 'SYNTH', verification_url: 'https://device.example/', interval: 5, expires_in: 600}}));
  await page.route(url => url.pathname === '/api/integrations/torbox/authorization/poll', route => {
    const {options, ...rest} = seen.held.integrations.torbox;
    seen.held.integrations.torbox = {...rest, options: {...options, api_token_configured: true}, configured: true, verified: true, enabled: true};
    return route.fulfill({json: {state: 'connected', integration_id: 'torbox', integration: seen.held.integrations.torbox}});
  });
  await card(page, 'torbox').locator('.dp-settings-disclosure').click();
  await card(page, 'torbox').locator('[data-action="connect-torbox"]').click();
  await expect(card(page, 'torbox').locator('[data-action="disconnect-torbox"]')).toBeVisible({timeout: 15_000});
  await expect(toggle(page, 'torbox')).toBeChecked();
  await expect(page.locator('.dp-modal-overlay')).toHaveCount(0);
  expect(seen.writes).toEqual([]);
});

test('in the setup wizard the offer opens over the service\'s view, once, and the wizard stays', async ({page}) => {
  const seen = await prepare(page);
  const call = (method, path) => page.evaluate(([method, path]) => window.downloadPulseAuth.fetch(path, {method}).then(r => r.status), [method, path]);
  await call('DELETE', '/api/setup/rerun');
  await page.locator('#sidebar-auth-row .dp-sidebar-profile').click();
  await page.locator('.dp-account-dialog [data-account-setup-rerun]').click();
  const wizard = page.locator('.dp-modal-dialog.dp-setup-dialog');
  await expect(wizard).toBeVisible();
  const deployment = await page.evaluate(() => window.downloadPulseAuth.authority.deployment_type);
  for (let i = 0; i < (deployment === 'standalone' ? 2 : 3); i += 1) {
    await wizard.locator('[data-modal-accept]').click();
    await page.waitForFunction(() => !document.querySelector('.dp-setup-dialog[aria-busy="true"]'));
  }
  await wizard.locator('[data-service="alldebrid"]').click();
  await wizard.locator('.dp-settings-provider-card--alldebrid button[data-action="test-alldebrid"]').first().click();
  await expect(offer(page)).toHaveCount(1);
  await offer(page).getByRole('button', {name: 'Activate'}).click();
  await expect.poll(() => seen.writes).toEqual([{id: 'alldebrid', body: {enabled: true, verified_configuration: 'saved-1'}}]);
  await expect(wizard.locator('[data-integration-enabled="alldebrid"]')).toBeChecked();
  await wizard.locator('[data-modal-cancel]').click();                       // back to the list: nothing asks again
  await expect(wizard.locator('.dp-setup-premium')).toBeVisible();
  await expect(offer(page)).toHaveCount(0);
  await call('DELETE', '/api/setup/rerun');
});
