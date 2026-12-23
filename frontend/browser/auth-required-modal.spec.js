const { test, expect } = require('@playwright/test');

async function isolateExternalFonts(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({
    status: 200,
    contentType: 'text/css',
    body: '',
  }));
}

function passwordMethod() {
  return {
    method: 'username_password',
    fields: [
      { name: 'username', required: true },
      { name: 'password', required: true },
    ],
  };
}

function keyMethod() {
  return {
    method: 'username_private_key',
    fields: [
      { name: 'username', required: true },
      { name: 'private_key', required: true },
      { name: 'passphrase', required: false },
    ],
  };
}

function authItem(id, challengeId, generation, methods, status = 'input_required') {
  return {
    id,
    name: `Authentication fixture ${id}`,
    status,
    progress: 0,
    size_bytes: 0,
    source: 'fixture',
    hash: '',
    label: '',
    created_at: '2026-09-02T00:00:00Z',
    error: null,
    error_message: null,
    input_required: status === 'input_required' ? {
      id: challengeId,
      generation,
      recipient: 'https://files.example',
      reason: 'auth_required',
      origin: 'provider',
      methods,
    } : null,
  };
}

async function installFixture(page, initialItems, onSubmit) {
  const items = new Map(initialItems.map(item => [Number(item.id), structuredClone(item)]));
  const submissions = [];
  const cancellations = [];

  const state = {
    item(id) { return items.get(Number(id)); },
    set(item) { items.set(Number(item.id), structuredClone(item)); },
    remove(id) { items.delete(Number(id)); },
    submissions,
    cancellations,
  };

  await page.route('**/api/torrents**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();

    if (path === '/api/torrents' && method === 'GET') {
      const requestedStatus = url.searchParams.get('status');
      const all = [...items.values()].filter(item => !requestedStatus || item.status === requestedStatus);
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({items: all, total: all.length}),
      });
    }

    const detail = path.match(/^\/api\/torrents\/(\d+)$/);
    if (detail && method === 'GET') {
      const item = items.get(Number(detail[1]));
      return route.fulfill({
        status: item ? 200 : 404,
        contentType: 'application/json',
        body: JSON.stringify(item || {detail: 'Transfer not found'}),
      });
    }

    const input = path.match(/^\/api\/torrents\/(\d+)\/input$/);
    if (input && method === 'POST') {
      const id = Number(input[1]);
      const body = request.postDataJSON();
      submissions.push({id, body});
      if (onSubmit) await onSubmit({id, body, state});
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ok: true, accepted: true, id, challenge_id: body.challenge_id}),
      });
    }

    const cancel = path.match(/^\/api\/torrents\/(\d+)\/cancel$/);
    if (cancel && method === 'POST') {
      const id = Number(cancel[1]);
      cancellations.push(id);
      const item = items.get(id);
      if (item) state.set({...item, status: 'cancelled', input_required: null});
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ok: true, id}),
      });
    }

    return route.continue();
  });

  return state;
}

async function openModal(page, {fields = true} = {}) {
  await page.goto('/');
  const modal = page.locator('[data-dp-input-required-modal]');
  await expect(modal).toBeVisible();
  await expect(modal.locator('#dp-auth-required-title')).toHaveText('Authentication Required');
  // The dialog takes focus with its first frame; a person types only after it.
  // One that offers no fields has nothing to type into.
  if (fields) await expect(modal.locator('[data-dp-auth-username]')).toBeFocused();
  return modal;
}

async function chooseKey(page, contents, name = 'id_test') {
  const chooserPromise = page.waitForEvent('filechooser');
  await page.locator('[data-dp-auth-key]').click();
  const chooser = await chooserPromise;
  await chooser.setFiles({
    name,
    mimeType: 'text/plain',
    buffer: Buffer.from(contents),
  });
  // setFiles resolves after dispatching the change event, not after the
  // runtime's asynchronous File.text() handler completes. Wait for ingestion
  // to clear the file input before tests begin editing credential fields.
  await page.waitForFunction(() => {
    const input = document.querySelector('[data-dp-auth-key-input]');
    return !!input && input.files && input.files.length === 0;
  });
}

const validKeyA = '-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZS1rZXktQQ==\n-----END OPENSSH PRIVATE KEY-----\n';
const validKeyB = '-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZS1rZXktQg==\n-----END OPENSSH PRIVATE KEY-----\n';

test('password-only AUTH_REQUIRED renders the generic neutral modal without key selection', async ({ page }) => {
  await isolateExternalFonts(page);
  await installFixture(page, [authItem(1001, 'challenge-password-only', 1, [passwordMethod()])]);
  const modal = await openModal(page);

  await expect(modal.locator('[data-dp-auth-username]')).toBeVisible();
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Password');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveAttribute('type', 'password');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-cancel]')).toBeVisible();
  await expect(modal.locator('[data-dp-auth-continue]')).toBeVisible();
  await page.screenshot({path:'test-results/checkpoint-auth-password-dark-desktop.png', fullPage:true});
});

// ── AUDIT-1.0.16 R2-1: the download and who receives what is typed ─────────

test('the modal names the download and the server that receives the sign-in, not DownloadPulse, as text', async ({ page }) => {
  await isolateExternalFonts(page);
  const item = authItem(1101, 'challenge-recipient', 1, [passwordMethod()]);
  item.name = '<img src=x onerror="window.__dpInjected=1">report.pdf';
  await installFixture(page, [item]);
  const modal = await openModal(page);
  await expect(modal.locator('[data-dp-auth-download]')).toHaveText('Download: <img src=x onerror="window.__dpInjected=1">report.pdf');
  await expect(modal.locator('[data-dp-auth-authority]')).toHaveText('Sign in to https://files.example');
  await expect(modal.locator('#dp-auth-required-recipient-note'))
    .toHaveText('DownloadPulse uses the credentials you enter here to authenticate with the displayed server. Enter credentials for that server, not your DownloadPulse account.');
  await expect(modal.locator('img')).toHaveCount(0);
  expect(await page.evaluate(() => window.__dpInjected)).toBeUndefined();
  await expect(modal.locator('[data-dp-auth-username]')).toBeVisible();
});

test('a sign-in whose recipient core cannot name offers no fields and sends nothing', async ({ page }) => {
  await isolateExternalFonts(page);
  const item = authItem(1102, 'challenge-unknown', 1, [passwordMethod(), keyMethod()]);
  delete item.input_required.recipient;
  const fixture = await installFixture(page, [item]);
  const modal = await openModal(page, {fields: false});
  await expect(modal.locator('[data-dp-auth-recipient-unknown]')).toHaveText(
    'DownloadPulse cannot tell which server would receive a sign-in for this download, so none can be entered here. Cancel the download if you did not expect this.');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-key]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-continue]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-cancel]')).toBeVisible();
  await page.keyboard.press('Enter');
  await page.waitForTimeout(300);
  expect(fixture.submissions).toHaveLength(0);
});

test('identity confirmation shows no credential disclosure and stays available without a recipient', async ({ page }) => {
  await isolateExternalFonts(page);
  const item = authItem(1104, 'challenge-identity', 1, [{method: 'server_identity', fields: []}]);
  Object.assign(item.input_required, {reason: 'server_identity_required', recipient: '', facts: [
    {name: 'server_host', value: 'sftp.example'}, {name: 'server_identity_algorithm', value: 'ed25519'},
    {name: 'server_identity_fingerprint', value: 'SHA256:fake-fingerprint-for-tests'}]});
  const fixture = await installFixture(page, [item]);
  await page.goto('/');
  const modal = page.locator('[data-dp-input-required-modal]');
  await expect(modal.locator('#dp-auth-required-title')).toHaveText('Verify Server Identity');
  await expect(modal.locator('#dp-auth-required-recipient-note')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-recipient-unknown]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-username]')).toHaveCount(0);
  await modal.locator('[data-dp-auth-continue]').click();
  await expect.poll(() => fixture.submissions.length).toBe(1);
  expect(fixture.submissions[0].body).toEqual({challenge_id: 'challenge-identity', method: 'server_identity'});
});

test('the same question re-bound to another server is a new decision: shown anew, typed fields cleared, its binding sent', async ({ page }) => {
  await isolateExternalFonts(page);
  const first = authItem(1105, 'challenge-bound', 1, [passwordMethod()]);
  first.input_required.binding = 'binding-files';
  const fixture = await installFixture(page, [first]);
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('first-user-sentinel');
  // Same id and generation; core's binding changed with the recipient (G9-R R2-3).
  const moved = structuredClone(first);
  Object.assign(moved.input_required, {recipient: 'https://mirror.example:8443', binding: 'binding-mirror'});
  fixture.set(moved);
  await expect(modal.locator('[data-dp-auth-authority]')).toHaveText('Sign in to https://mirror.example:8443', {timeout: 10_000});
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('');
  await modal.locator('[data-dp-auth-username]').fill('mirror-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('mirror-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect.poll(() => fixture.submissions.length).toBe(1);
  expect(fixture.submissions[0].body.binding).toBe('binding-mirror');
});

test('a question reissued for another server does not carry what was typed to it', async ({ page }) => {
  await isolateExternalFonts(page);
  const moved = authItem(1103, 'challenge-moved', 2, [passwordMethod()]);
  moved.input_required.recipient = 'https://mirror.example:8443';
  const fixture = await installFixture(page, [authItem(1103, 'challenge-first', 1, [passwordMethod()])],
    async ({state}) => state.set(moved));
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('first-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('first-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal.locator('[data-dp-auth-authority]')).toHaveText('Sign in to https://mirror.example:8443');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('');
  expect(fixture.submissions).toHaveLength(1);
});

test('key selection is challenge-driven, validates locally, becomes textual green state, and switches Password to optional Passphrase', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [authItem(1002, 'challenge-both', 1, [passwordMethod(), keyMethod()])]);
  const modal = await openModal(page);

  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Password');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveText('Select Keyfile');

  await chooseKey(page, 'definitely not a private key', 'invalid.txt');
  await expect(modal.locator('[data-dp-auth-error]')).toHaveText('The selected key is not valid.');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveAttribute('aria-pressed', 'false');
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Password');
  expect(fixture.submissions).toHaveLength(0);

  await chooseKey(page, validKeyA, 'id_a');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveClass(/is-selected/);
  await expect(modal.locator('[data-dp-auth-key]')).toHaveAttribute('aria-pressed', 'true');
  await expect(modal.locator('[data-dp-auth-key]')).toContainText('Key supplied');
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Passphrase');
  await expect(modal.locator('[data-dp-auth-secret]')).not.toHaveAttribute('required', '');
  await page.screenshot({path:'test-results/checkpoint-auth-key-dark-desktop.png', fullPage:true});
});

test('password authentication keeps the modal open while busy and closes when the challenge resolves even if the transfer is only queued', async ({ page }) => {
  await isolateExternalFonts(page);
  let releaseSubmission;
  const submissionGate = new Promise(resolve => { releaseSubmission = resolve; });
  const fixture = await installFixture(
    page,
    [authItem(1003, 'challenge-password-success', 1, [passwordMethod()])],
    async ({id, state}) => {
      await submissionGate;
      state.set(authItem(id, 'resolved', 2, [], 'queued'));
    },
  );
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('success-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('success-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();

  await expect(modal).toBeVisible();
  await expect(modal).toHaveAttribute('aria-busy', 'true');
  await expect(modal.locator('[data-dp-auth-continue]')).toHaveText('Authenticating…');
  releaseSubmission();
  await expect(modal).toBeHidden();

  expect(fixture.submissions).toHaveLength(1);
  expect(fixture.submissions[0].body).toEqual({
    challenge_id: 'challenge-password-success',
    method: 'username_password',
    username: 'success-user-sentinel',
    password: 'success-password-sentinel',
  });
  expect(fixture.item(1003).status).toBe('queued');
});

test('rejected password authentication preserves session fields, adopts the regenerated challenge, and retries successfully', async ({ page }) => {
  await isolateExternalFonts(page);
  let attempt = 0;
  const fixture = await installFixture(
    page,
    [authItem(1004, 'challenge-A', 1, [passwordMethod()])],
    async ({id, state}) => {
      attempt += 1;
      if (attempt === 1) state.set(authItem(id, 'challenge-B', 2, [passwordMethod()]));
      else state.set(authItem(id, 'resolved', 3, [], 'queued'));
    },
  );
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('retry-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('wrong-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();

  await expect(modal.locator('[data-dp-auth-error]')).toContainText('Authentication failed');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('retry-user-sentinel');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('wrong-password-sentinel');
  await expect(modal.locator('[data-dp-auth-continue]')).toBeEnabled();
  await page.screenshot({path:'test-results/checkpoint-auth-rejected-dark-desktop.png', fullPage:true});

  await modal.locator('[data-dp-auth-secret]').fill('correct-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal).toBeHidden();

  expect(fixture.submissions.map(entry => entry.body.challenge_id)).toEqual(['challenge-A', 'challenge-B']);
});

test('key replacement discards key A from submission and unencrypted key authentication permits an empty passphrase', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1005, 'challenge-key', 1, [keyMethod()])],
    async ({id, state}) => state.set(authItem(id, 'resolved', 2, [], 'queued')),
  );
  const modal = await openModal(page);

  await chooseKey(page, validKeyA, 'key-a');
  await expect(modal.locator('[data-dp-auth-key]')).toContainText('Key supplied');
  await chooseKey(page, validKeyB, 'key-b');
  await modal.locator('[data-dp-auth-username]').fill('key-user-sentinel');
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Passphrase');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal).toBeHidden();

  expect(fixture.submissions).toHaveLength(1);
  const body = fixture.submissions[0].body;
  expect(body.method).toBe('username_private_key');
  expect(body.private_key).toBe(validKeyB);
  expect(body.private_key).not.toBe(validKeyA);
  expect(body).not.toHaveProperty('passphrase');
});

test('wrong passphrase preserves username, selected key, and passphrase until a corrected retry succeeds', async ({ page }) => {
  await isolateExternalFonts(page);
  let attempt = 0;
  const fixture = await installFixture(
    page,
    [authItem(1006, 'key-pass-A', 1, [keyMethod()])],
    async ({id, state}) => {
      attempt += 1;
      if (attempt === 1) state.set(authItem(id, 'key-pass-B', 2, [keyMethod()]));
      else state.set(authItem(id, 'resolved', 3, [], 'queued'));
    },
  );
  const modal = await openModal(page);
  await chooseKey(page, validKeyA);
  await modal.locator('[data-dp-auth-username]').fill('passphrase-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('wrong-passphrase-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();

  await expect(modal.locator('[data-dp-auth-error]')).toContainText('Authentication failed');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('passphrase-user-sentinel');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveAttribute('aria-pressed', 'true');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('wrong-passphrase-sentinel');

  await modal.locator('[data-dp-auth-secret]').fill('correct-passphrase-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal).toBeHidden();
  expect(fixture.submissions.map(entry => entry.body.challenge_id)).toEqual(['key-pass-A', 'key-pass-B']);
});

test('challenge regeneration removes key UI and clears key/passphrase when the new challenge no longer advertises key authentication', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1007, 'method-A', 1, [passwordMethod(), keyMethod()])],
    async ({id, state}) => state.set(authItem(id, 'method-B', 2, [passwordMethod()])),
  );
  const modal = await openModal(page);
  await chooseKey(page, validKeyA);
  await modal.locator('[data-dp-auth-username]').fill('method-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('key-passphrase-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();

  await expect(modal.locator('[data-dp-auth-error]')).toContainText('Authentication failed');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveCount(0);
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Password');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('method-user-sentinel');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('');
  expect(fixture.submissions[0].body.challenge_id).toBe('method-A');
});

test('successful authentication closes on challenge resolution while the same logical transfer remains paused', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1008, 'paused-auth', 1, [passwordMethod()])],
    async ({id, state}) => state.set(authItem(id, 'resolved', 2, [], 'paused')),
  );
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('paused-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('paused-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal).toBeHidden();
  expect(fixture.item(1008).id).toBe(1008);
  expect(fixture.item(1008).status).toBe('paused');
});

test('the explicit Cancel control resolves the canonical pending challenge exactly once', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [authItem(1009, 'cancel-A', 1, [passwordMethod()])]);
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('cancel-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('cancel-password-sentinel');
  await expect(modal).toBeVisible();
  expect(fixture.cancellations).toEqual([]);  // nothing is cancelled before the explicit action
  await modal.locator('[data-dp-auth-cancel]').click();
  // The dialog retires only as the consequence of that one explicit request.
  await expect(modal).toBeHidden();
  expect(fixture.cancellations).toEqual([1009]);
  await page.waitForTimeout(500);
  expect(fixture.cancellations).toEqual([1009]);
});

// The dialog is a blocking required-input surface: passive dismissal never
// retires the challenge and never cancels the transfer.
test('a backdrop click or a click elsewhere on the page is inert', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [authItem(1030, 'backdrop-A', 1, [passwordMethod()])]);
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('backdrop-user-sentinel');
  const overlay = page.locator('[data-dp-auth-required-overlay]');
  // The overlay's own surface (outside the dialog), then the page chrome it covers.
  await overlay.click({position: {x: 4, y: 4}});
  const topbar = await page.locator('#topbar').boundingBox();
  await page.mouse.click(topbar.x + topbar.width - 8, topbar.y + topbar.height / 2);
  await page.mouse.click(8, (await page.viewportSize()).height - 8);
  await page.waitForTimeout(500);
  await expect(modal).toBeVisible();
  await expect(modal).toHaveAttribute('data-dp-auth-transfer-id', '1030');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('backdrop-user-sentinel');
  expect(fixture.cancellations).toEqual([]);
  expect(fixture.item(1030).status).toBe('input_required');
  expect(fixture.item(1030).input_required.id).toBe('backdrop-A');
});

test('Escape is inert and never cancels the transfer', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [authItem(1031, 'escape-A', 1, [passwordMethod()])]);
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('escape-user-sentinel');
  await page.keyboard.press('Escape');
  await modal.locator('[data-dp-auth-secret]').focus();
  await page.keyboard.press('Escape');
  await page.waitForTimeout(500);
  await expect(modal).toBeVisible();
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('escape-user-sentinel');
  expect(fixture.cancellations).toEqual([]);
  expect(fixture.item(1031).input_required.id).toBe('escape-A');
  // The dialog still works afterwards: the explicit answer is submitted normally.
  await modal.locator('[data-dp-auth-secret]').fill('escape-password-sentinel');
  await modal.locator('[data-dp-auth-continue]').click();
  await expect.poll(() => fixture.submissions.length).toBe(1);
  expect(fixture.submissions[0]).toMatchObject({id: 1031, body: {challenge_id: 'escape-A'}});
  expect(fixture.cancellations).toEqual([]);
});

test('Tab and Shift+Tab stay trapped inside the dialog after passive dismissal attempts', async ({ page }) => {
  await isolateExternalFonts(page);
  await installFixture(page, [authItem(1032, 'trap-A', 1, [passwordMethod()])]);
  const modal = await openModal(page);
  await page.locator('[data-dp-auth-required-overlay]').click({position: {x: 4, y: 4}});
  await page.keyboard.press('Escape');
  const controls = modal.locator('button:not([disabled]), input:not([disabled]):not([type="file"])');
  const count = await controls.count();
  expect(count).toBeGreaterThan(1);
  const inside = () => page.evaluate(() =>
    !!document.activeElement && !!document.activeElement.closest('[data-dp-input-required-modal]'));
  await controls.last().focus();
  await page.keyboard.press('Tab');
  expect(await inside()).toBe(true);
  await expect(controls.first()).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(controls.last()).toBeFocused();
  for (let i = 0; i < count + 2; i += 1) {
    await page.keyboard.press('Tab');
    expect(await inside()).toBe(true);
  }
  await expect(modal).toBeVisible();
});

test('multiple simultaneous challenges are queued deterministically and never carry credentials into the next transfer', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [
    authItem(1012, 'queue-B', 1, [passwordMethod()]),
    authItem(1011, 'queue-A', 1, [passwordMethod()]),
  ]);
  let modal = await openModal(page);
  await expect(modal).toHaveAttribute('data-dp-auth-transfer-id', '1011');
  await modal.locator('[data-dp-auth-username]').fill('transfer-A-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('transfer-A-password-sentinel');
  await modal.locator('[data-dp-auth-cancel]').click();

  modal = page.locator('[data-dp-input-required-modal]');
  await expect(modal).toBeVisible();
  await expect(modal).toHaveAttribute('data-dp-auth-transfer-id', '1012');
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('');
  expect(fixture.cancellations).toEqual([1011]);
});

test('page reload restores the challenge but not username, key, or passphrase session material', async ({ page }) => {
  await isolateExternalFonts(page);
  await installFixture(page, [authItem(1013, 'reload-key', 1, [passwordMethod(), keyMethod()])]);
  let modal = await openModal(page);
  await chooseKey(page, validKeyA);
  await modal.locator('[data-dp-auth-username]').fill('reload-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('reload-passphrase-sentinel');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveAttribute('aria-pressed', 'true');

  await page.reload();
  modal = page.locator('[data-dp-input-required-modal]');
  await expect(modal).toBeVisible();
  await expect(modal.locator('[data-dp-auth-username]')).toHaveValue('');
  await expect(modal.locator('[data-dp-auth-secret-label]')).toHaveText('Password');
  await expect(modal.locator('[data-dp-auth-secret]')).toHaveValue('');
  await expect(modal.locator('[data-dp-auth-key]')).toHaveAttribute('aria-pressed', 'false');
});

test('authentication sentinels never enter browser persistence, URL/history, or console output', async ({ page }) => {
  await isolateExternalFonts(page);
  await page.addInitScript(() => {
    window.__dpAuthLeakHits = [];
    const originalSet = Storage.prototype.setItem;
    Storage.prototype.setItem = function(key, value) {
      const probe = `${key}:${value}`;
      if (probe.includes('auth-storage-sentinel')) window.__dpAuthLeakHits.push(`storage:${probe}`);
      return originalSet.call(this, key, value);
    };
    for (const method of ['log', 'info', 'warn', 'error']) {
      const original = console[method];
      console[method] = function(...args) {
        const probe = args.map(value => String(value)).join(' ');
        if (probe.includes('auth-storage-sentinel')) window.__dpAuthLeakHits.push(`console:${probe}`);
        return original.apply(this, args);
      };
    }
  });
  await installFixture(page, [authItem(1014, 'leak-check', 1, [passwordMethod(), keyMethod()])]);
  const modal = await openModal(page);
  await chooseKey(page,
    '-----BEGIN OPENSSH PRIVATE KEY-----\nauth-storage-sentinel-key\n-----END OPENSSH PRIVATE KEY-----\n',
    'leak-key');
  await modal.locator('[data-dp-auth-username]').fill('auth-storage-sentinel-user');
  await modal.locator('[data-dp-auth-secret]').fill('auth-storage-sentinel-passphrase');

  const probe = await page.evaluate(async () => {
    const local = Object.fromEntries(Object.keys(localStorage).map(key => [key, localStorage.getItem(key)]));
    const session = Object.fromEntries(Object.keys(sessionStorage).map(key => [key, sessionStorage.getItem(key)]));
    const databases = indexedDB.databases ? await indexedDB.databases() : [];
    return {
      local: JSON.stringify(local),
      session: JSON.stringify(session),
      url: location.href,
      history: history.state == null ? '' : JSON.stringify(history.state),
      databases: JSON.stringify(databases),
      hits: window.__dpAuthLeakHits || [],
    };
  });
  for (const value of [probe.local, probe.session, probe.url, probe.history, probe.databases]) {
    expect(value).not.toContain('auth-storage-sentinel');
  }
  expect(probe.hits).toEqual([]);
});

test('modal keeps dialog semantics, focus containment, light-theme readability hooks, and mobile-width geometry', async ({ page }) => {
  await isolateExternalFonts(page);
  await page.setViewportSize({width: 390, height: 800});
  await installFixture(page, [authItem(1015, 'mobile-auth', 1, [passwordMethod(), keyMethod()])]);
  const modal = await openModal(page);

  await expect(modal).toHaveAttribute('role', 'dialog');
  await expect(modal).toHaveAttribute('aria-modal', 'true');
  await expect(modal.locator('[data-dp-auth-username]')).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(modal.locator('[data-dp-auth-continue]')).toBeFocused();

  await page.evaluate(() => document.body.classList.add('light'));
  const geometry = await modal.evaluate(node => {
    const rect = node.getBoundingClientRect();
    return {left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width};
  });
  expect(geometry.left).toBeGreaterThanOrEqual(0);
  expect(geometry.right).toBeLessThanOrEqual(390);
  expect(geometry.top).toBeGreaterThanOrEqual(0);
  expect(geometry.bottom).toBeLessThanOrEqual(800);
  expect(geometry.width).toBeGreaterThan(300);
  await page.screenshot({path:'test-results/checkpoint-auth-light-mobile.png', fullPage:true});
});
// ── Enter is the keyboard form of Continue only for an unambiguous credential ─

function optionalPasswordMethod() {
  return {
    method: 'username_password',
    fields: [
      { name: 'username', required: true },
      { name: 'password', required: false },
    ],
  };
}

test('Enter with both username and password submits exactly once through the Continue path', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1040, 'enter-complete', 1, [passwordMethod()])],
    async ({id, state}) => state.set(authItem(id, 'resolved', 2, [], 'queued')),
  );
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('enter-user-sentinel');
  await modal.locator('[data-dp-auth-secret]').fill('enter-password-sentinel');
  await page.keyboard.press('Enter');
  await expect(modal).toBeHidden();
  await page.waitForTimeout(300);
  expect(fixture.submissions).toHaveLength(1);
  // The same validated submission Continue sends: same endpoint, same shape.
  expect(fixture.submissions[0]).toEqual({id: 1040, body: {
    challenge_id: 'enter-complete', method: 'username_password',
    username: 'enter-user-sentinel', password: 'enter-password-sentinel',
  }});
});

for (const incomplete of [
  {name: 'username only', username: 'only-user', password: '', message: 'Password is required.'},
  {name: 'password only', username: '', password: 'only-password', message: 'Username is required.'},
  {name: 'neither field', username: '', password: '', message: 'Username is required.'},
]) {
  test(`Enter with ${incomplete.name} validates inline and never submits`, async ({ page }) => {
    await isolateExternalFonts(page);
    // Password is optional here: only the explicit Continue may proceed with a
    // partial credential set, never the keyboard shortcut.
    const fixture = await installFixture(page, [authItem(1041, 'enter-incomplete', 1, [optionalPasswordMethod()])]);
    const modal = await openModal(page);
    await modal.locator('[data-dp-auth-username]').fill(incomplete.username);
    await modal.locator('[data-dp-auth-secret]').fill(incomplete.password);
    for (const field of ['[data-dp-auth-username]', '[data-dp-auth-secret]']) {
      await modal.locator(field).focus();
      await page.keyboard.press('Enter');
      await expect(modal.locator('[data-dp-auth-error]')).toHaveText(incomplete.message);
    }
    await page.waitForTimeout(300);
    await expect(modal).toBeVisible();
    await expect(modal.locator('[data-dp-auth-continue]')).toBeEnabled();
    expect(fixture.submissions).toEqual([]);
    expect(fixture.cancellations).toEqual([]);
  });
}

test('explicit Continue still proceeds with an intentionally partial credential set', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1042, 'continue-partial', 1, [optionalPasswordMethod()])],
    async ({id, state}) => state.set(authItem(id, 'resolved', 2, [], 'queued')),
  );
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('passwordless-user');
  await page.keyboard.press('Enter');
  await expect(modal.locator('[data-dp-auth-error]')).toHaveText('Password is required.');
  expect(fixture.submissions).toEqual([]);
  await modal.locator('[data-dp-auth-continue]').click();
  await expect(modal).toBeHidden();
  expect(fixture.submissions).toHaveLength(1);
  expect(fixture.submissions[0].body).toEqual({
    challenge_id: 'continue-partial', method: 'username_password', username: 'passwordless-user', password: '',
  });
});

test('private-key Enter keeps the key form\'s own required fields and submits through the same path', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(
    page,
    [authItem(1043, 'enter-key', 1, [keyMethod()])],
    async ({id, state}) => state.set(authItem(id, 'resolved', 2, [], 'queued')),
  );
  const modal = await openModal(page);
  await chooseKey(page, validKeyA, 'key-enter');
  await modal.locator('[data-dp-auth-secret]').focus();
  await page.keyboard.press('Enter');
  await expect(modal.locator('[data-dp-auth-error]')).toHaveText('Username is required.');
  expect(fixture.submissions).toEqual([]);
  await modal.locator('[data-dp-auth-username]').fill('key-enter-user');
  // An empty optional passphrase is legitimate for an unencrypted key.
  await modal.locator('[data-dp-auth-secret]').focus();
  await page.keyboard.press('Enter');
  await expect(modal).toBeHidden();
  expect(fixture.submissions).toHaveLength(1);
  expect(fixture.submissions[0].body.method).toBe('username_private_key');
  expect(fixture.submissions[0].body.private_key).toBe(validKeyA);
  expect(fixture.submissions[0].body).not.toHaveProperty('passphrase');
});

test('Enter never makes passive dismissal destructive: Escape stays inert and Cancel cancels once', async ({ page }) => {
  await isolateExternalFonts(page);
  const fixture = await installFixture(page, [authItem(1044, 'enter-dismissal', 1, [passwordMethod()])]);
  const modal = await openModal(page);
  await modal.locator('[data-dp-auth-username]').fill('dismissal-user');
  await page.keyboard.press('Enter');
  await page.keyboard.press('Escape');
  await page.locator('[data-dp-auth-required-overlay]').click({position: {x: 4, y: 4}});
  await page.waitForTimeout(300);
  await expect(modal).toBeVisible();
  expect(fixture.submissions).toEqual([]);
  expect(fixture.cancellations).toEqual([]);
  await modal.locator('[data-dp-auth-cancel]').click();
  await expect(modal).toBeHidden();
  await page.waitForTimeout(300);
  expect(fixture.cancellations).toEqual([1044]);
});
