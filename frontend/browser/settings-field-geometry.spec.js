const { test, expect } = require('@playwright/test');
const { motionSettled } = require('./motion-settled');
const { settingsAtRest } = require('./settings-at-rest');

/* DP 1.0.13 work items J and K -- RENDERED geometry, not selector equality.
 *
 *  J: a field label's left edge equals its control's OUTER BOX left edge.
 *  K: a single-line checkbox shares its label text's visual centreline.
 *
 * The Usenet cards are rendered from an injected canonical settings document
 * rather than by persisting servers: geometry is what is under test, and this
 * way the spec leaves no shared backend state behind for another spec. */

const TOLERANCE = 0.5;

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route =>
    route.fulfill({status: 200, contentType: 'text/css', body: ''}));
}

async function openSettings(page, tab) {
  await page.locator('#sidebar .nav-item[data-view="settings"]').click();
  await expect(page.locator('#view-settings')).toHaveClass(/\bactive\b/);
  await motionSettled(page, '#content');
  await page.locator(`#view-settings [data-tab="${tab}"]:not(.dp-motion-still *)`).click();
  await expect(page.locator(`.dp-settings-panel[data-panel="${tab}"]`)).toBeVisible();
  // No press lands while the tab's slide is in flight (G49; Browser Runtime 49653434331).
  await settingsAtRest(page);
}

const USENET_FIXTURE = {
  enabled: true, priority: 0, name: 'Usenet', kind: 'provider_executor', configured: true,
  presentation: {status_name: 'Usenet', premium: true, status_endpoint: null,
    static_status: 'healthy', display_order: 20, status_group: null, status_group_label: null,
    status_tier: 'general_family', status_tier_label: 'General'},
  options: {
    operation_timeout_seconds: 30, article_cache_megabytes: 1024,
    direct_write: true, max_acquisition_retries: 3,
    servers: [{
      id: 'geometry-fixture', host: 'news.example.com', port: 563, ssl: true,
      username: 'u', password: '', password_configured: true,
      connections: 8, priority: 0, articles_per_request: 2, timeout_seconds: 60,
      enabled: true, display_name: '',
    }],
  },
};

/** Render the Sources panel with exactly one configured Usenet server.
 *
 * The settings document is served to the page rather than persisted, so the
 * Settings owner's own reload keeps returning the same fixture and nothing is
 * left behind in the shared backend. */
async function usenetServerCard(page) {
  const live = await page.request.get('/api/settings').then(response => response.json());
  const document_ = {...live, integrations: {...live.integrations, usenet: USENET_FIXTURE}};
  await page.route(url => url.pathname === '/api/settings', route =>
    (route.request().method() === 'GET'
      ? route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(document_)})
      : route.fallback()));
  await page.goto('/');
  await openSettings(page, 'sources');
  await revealUsenet(page);
  const card = page.locator('[data-usenet-collection] [data-usenet-server-id]');
  await expect(card).toHaveCount(1);
  await card.locator('[data-usenet-advanced-toggle]').click();
  await expect(card.locator('[data-usenet-field="connections"]')).toBeVisible();
  return card;
}

test('every Usenet server field label aligns with its control outer box', async ({page}) => {
  await isolateExternalFonts(page);
  await usenetServerCard(page);

  const deltas = await page.evaluate(() => {
    const out = {};
    const card = document.querySelector('[data-usenet-collection] [data-usenet-server-id]');
    for (const field of card.querySelectorAll('.dp-usenet-field')) {
      const label = field.querySelector('.form-label');
      const control = field.querySelector('.input');
      if (!label || !control || control.getBoundingClientRect().width === 0) continue;
      // A control inside a compound field (Password, with its Clear) is drawn
      // bare: the field's border is the control's outer box.
      const outer = control.closest('.dp-action-field') || control;
      out[control.dataset.usenetField] =
        label.getBoundingClientRect().left - outer.getBoundingClientRect().left;
    }
    return out;
  });
  for (const name of ['host', 'port', 'username', 'password', 'connections', 'priority',
                      'articles_per_request', 'timeout_seconds']) {
    expect(deltas, `missing ${name}`).toHaveProperty(name);
    expect(Math.abs(deltas[name]), `${name} delta ${deltas[name]}`).toBeLessThanOrEqual(TOLERANCE);
  }
});

test('representative pre-existing Settings fields use the same canonical datum', async ({page}) => {
  await isolateExternalFonts(page);
  await page.goto('/');
  // DP 1.0.13: the Downloads tuning and safety controls became cells of the
  // compact tuning-cell collection, whose label/control/help are each CENTRED
  // on the cell's own axis -- a different, deliberate grammar. They are
  // therefore not cases for the left-hand form datum; their own geometry is
  // proven by settings-providers-layout.spec.js. The Download Folder field,
  // which is still an ordinary full-width field, keeps the datum.
  const cases = [
    ['sources', 'dp-settings-field-alldebrid-api-key'],
    ['downloads', 'dp-settings-field-download-folder'],
    // DP 1.0.13: every Notifications control joined the inline grammar, so
    // that tab carries no stacked field for this datum to sample -- its own
    // geometry is proven by settings-notifications-persistence.spec.js. The
    // terminal Data & Maintenance migration did the same: Backup Folder is an
    // inline island field and the five retention values are compact tuning
    // cells (a deliberately CENTRED grammar), so that tab carries no stacked
    // field either and its geometry is proven by test_settings_database_wipe_ui.
    // DP 1.0.13: Username joined the inline grammar with the rest of the
    // Authentication card. The allowlists keep the stacked full-width field,
    // so they are what carries the datum on this tab -- and the Usenet server
    // card above carries the SAME datum on a different surface, which is what
    // keeps it shared rather than local to one card.
    ['authentication', 'dp-settings-field-oidc-allowed-subjects'],
    ['authentication', 'dp-settings-field-oidc-allowed-emails'],
    ['authentication', 'dp-settings-field-oidc-allowed-groups'],
  ];
  let checked = 0;
  for (const [tab, id] of cases) {
    await openSettings(page, tab);
    const delta = await page.evaluate(fieldId => {
      const control = document.getElementById(fieldId);
      if (!control) return null;
      const field = control.closest('.dp-settings-field');
      const label = field && field.querySelector(':scope > .form-label');
      if (!label || control.getBoundingClientRect().width === 0) return null;
      return label.getBoundingClientRect().left - control.getBoundingClientRect().left;
    }, id);
    if (delta === null) continue;   // not rendered in this configuration
    checked += 1;
    expect(Math.abs(delta), `${tab}/${id} delta ${delta}`).toBeLessThanOrEqual(TOLERANCE);
  }
  // The point of the case list is that the datum is SHARED, so it has to prove
  // itself on more than one pre-existing field.
  expect(checked).toBeGreaterThanOrEqual(3);
});

/* DP 1.0.13 final interaction pass: the clear-stored-password CHECKBOX is gone.
 * Whether the operator means a destructive action is now the one canonical
 * Settings confirmation's question, asked when they act -- so there is no
 * card-local checkbox to align against its own label text, and no datum here to
 * restate. DP 1.0.14: the action is Clear, INSIDE the Password field (the
 * shared compound field), and it must still be ONE explicit destructive
 * control, vertically centred in the field that holds it. */
test('the clear-stored-password action is one explicit destructive control inside its field', async ({page}) => {
  await isolateExternalFonts(page);
  const card = await usenetServerCard(page);
  const row = card.locator('.dp-usenet-field--password .dp-action-field');
  await expect(row).toHaveCount(1);

  const action = row.locator('[data-usenet-action="clear-password"]');
  await expect(action).toHaveCount(1);
  await expect(action).toHaveClass(/btn-danger/);
  await expect(action).toHaveText('Clear');
  await expect(action).toBeEnabled();
  // No confirmation representation survives on the card, in either theme.
  await expect(row.locator('input[type="checkbox"]')).toHaveCount(0);
  await expect(row.locator('label')).toHaveCount(0);

  for (const light of [false, true]) {
    await page.evaluate(isLight => document.body.classList.toggle('light', isLight), light);
    // The control is vertically centred on the field it sits in.
    const delta = await page.evaluate(() => {
      const target = document.querySelector('.dp-usenet-field--password .dp-action-field');
      const button = target.querySelector('[data-usenet-action="clear-password"]')
        .getBoundingClientRect();
      const host = target.getBoundingClientRect();
      return ((button.top + button.bottom) / 2) - ((host.top + host.bottom) / 2);
    });
    expect(Math.abs(delta), `theme light=${light} delta ${delta}`).toBeLessThanOrEqual(1);
  }
  await page.evaluate(() => document.body.classList.remove('light'));
});

/* The Usenet card renders COLLAPSED: expansion is LOCAL presentation state,
 * never a projection of enabled/configured/verified state. The server
 * collection lives inside its body, so opening it through the canonical
 * disclosure is how this spec reaches the collection -- exactly as an
 * operator does, and writing no canonical state. */
async function revealUsenet(page) {
  const card = page.locator('.dp-settings-provider-card--usenet');
  const disclosure = card.locator('.dp-settings-disclosure');
  if ((await disclosure.getAttribute('aria-expanded')) !== 'true') await disclosure.click();
  await expect(card.locator(':scope > .card-body')).toBeVisible();
}

/* 1.0.18 C7: a number field that carries a unit draws [-] VALUE UNIT [+]: the
 * unit sits between the value and the plus, inside the one field border, and a
 * field without a unit keeps [-] VALUE [+]. Read along the field's own inline
 * direction, so a right-to-left page mirrors it. Rendered geometry of every
 * unit-bearing number field, not markup. */
const UNIT_FIELDS = {
  notifications: ['update_check_interval_hours', 'stats_report_interval_hours'],
  maintenance: ['backup_interval_hours', 'backup_keep_days', 'backup_max_retained',
    'stats_snapshot_interval_minutes', 'stats_snapshot_keep_days'],
  authentication: ['auth_session_lifetime_hours'],
};

// [-], the value's own content box, the unit (if any) and [+] of each stepper
// holding one of `selectors`, in inline order, and whether all sit inside the field.
function stepperOrder(page, selectors) {
  return page.evaluate(selectors => selectors.map(selector => {
    const input = document.querySelector(selector);
    const stepper = input.closest('.runtime-cap-stepper');
    const field = stepper.closest('.dp-action-field') || stepper;
    const rtl = getComputedStyle(stepper).direction === 'rtl';
    const start = box => rtl ? -box.right : box.left, end = box => rtl ? -box.left : box.right;
    const s = getComputedStyle(input), b = input.getBoundingClientRect();
    const inset = side => parseFloat(s[`border${side}Width`]) + parseFloat(s[`padding${side}`]);
    const value = {left: b.left + inset('Left'), right: b.right - inset('Right')};
    const [minus, plus] = ['-1', '1'].map(step => stepper.querySelector(`:scope > [data-dp-number-step="${step}"]`).getBoundingClientRect());
    const unitNode = field.querySelector('.dp-settings-field-unit');
    const unit = unitNode?.getBoundingClientRect();
    const order = [minus, value, ...(unit ? [unit] : []), plus];
    const outer = field.getBoundingClientRect();
    return {
      selector, unit: unitNode?.textContent.trim() || null, dir: rtl ? 'rtl' : 'ltr',
      ordered: order.every((box, k) => k === 0 || end(order[k - 1]) <= start(box) + 0.5),
      inside: [minus, plus, ...(unit ? [unit] : [])].every(box => box.left >= outer.left - 0.5 && box.right <= outer.right + 0.5),
      unitHidden: unitNode ? unitNode.getAttribute('aria-hidden') === 'true' : null,
    };
  }), selectors);
}

async function openDisclosure(locator) {
  if ((await locator.getAttribute('aria-expanded')) !== 'true') await locator.click();
  await expect(locator).toHaveAttribute('aria-expanded', 'true');
}

async function unitFieldsIn(page, tab) {
  await openSettings(page, tab);
  if (tab === 'notifications') await openDisclosure(page.locator('.dp-settings-panel[data-panel="notifications"] .dp-settings-subsection .dp-settings-disclosure'));
  if (tab === 'maintenance') await openDisclosure(page.locator('#view-settings [data-disclosure-persist="section:backup-retention"]'));
  await motionSettled(page, '#view-settings');
  return stepperOrder(page, UNIT_FIELDS[tab].map(key => `#view-settings [data-setting="${key}"]`));
}

test('a number field with a unit draws [-] value unit [+]; one without keeps [-] value [+]', async ({page}) => {
  await isolateExternalFonts(page);
  await page.goto('/');
  const expected = (selectors, unit) => selectors.map(selector =>
    ({selector, unit, dir: 'ltr', ordered: true, inside: true, unitHidden: unit === null ? null : true}));
  const units = {update_check_interval_hours: 'hours', stats_report_interval_hours: 'hours', backup_interval_hours: 'hours',
    backup_keep_days: 'days', backup_max_retained: 'backups', stats_snapshot_interval_minutes: 'minutes',
    stats_snapshot_keep_days: 'days', auth_session_lifetime_hours: 'hours'};
  for (const tab of Object.keys(UNIT_FIELDS)) {
    const got = await unitFieldsIn(page, tab);
    expect(got, tab).toEqual(UNIT_FIELDS[tab].map(key =>
      expected([`#view-settings [data-setting="${key}"]`], units[key])[0]));
  }
  // The Delivery Profile editor's Retention shares the same field (read, never saved).
  await openSettings(page, 'users');
  await page.locator('[data-user-action="create-profile"]').click();
  const retention = '.dp-modal-dialog.dp-profile-dialog [data-profile-input="retention_hours"]';
  await expect(page.locator(retention)).toBeVisible();
  await motionSettled(page);
  expect(await stepperOrder(page, [retention])).toEqual(expected([retention], 'hours'));
  // Its steps still step its value from where they now sit (unsaved: the dialog is dismissed).
  const stepper = page.locator(retention).locator('xpath=..');
  await expect(page.locator(retention)).toHaveValue('168');
  await stepper.locator('[data-dp-number-step="1"]').click();
  await expect(page.locator(retention)).toHaveValue('169');
  await stepper.locator('[data-dp-number-step="-1"]').click();
  await expect(page.locator(retention)).toHaveValue('168');
  await page.keyboard.press('Escape');
  await expect(page.locator(retention)).toHaveCount(0);
  // A number field without a unit (Usenet connections) is unchanged: [-] value [+].
  await openSettings(page, 'downloads');
  const plain = await page.evaluate(() => {
    const input = [...document.querySelectorAll('#view-settings .runtime-cap-stepper > input')]
      .find(node => node.getClientRects().length && node.dataset.setting && !node.closest('.dp-action-field'));
    return input && `#view-settings [data-setting="${input.dataset.setting}"]`;
  });
  expect(plain).toBeTruthy();
  expect(await stepperOrder(page, [plain])).toEqual(expected([plain], null));

  // At a phone width, in Arabic (right to left): the same order, mirrored.
  await unitFieldsIn(page, 'maintenance');
  await page.setViewportSize({width: 390, height: 900});
  await page.evaluate(() => window.DPI18n.setLocale('ar', {catalog: '/i18n/ar.js', dir: 'rtl'}));
  await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
  await motionSettled(page, '#view-settings');
  const rtl = await stepperOrder(page, UNIT_FIELDS.maintenance.map(key => `#view-settings [data-setting="${key}"]`));
  expect(rtl.map(({dir, ordered, inside}) => ({dir, ordered, inside})))
    .toEqual(UNIT_FIELDS.maintenance.map(() => ({dir: 'rtl', ordered: true, inside: true})));
});
