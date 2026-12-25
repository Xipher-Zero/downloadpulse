const { test, expect } = require('@playwright/test');

/* 1.0.12 V2: the desktop window closes to the tray showing nothing. The
 * supervisor has the backend send the window's own signed-in page alone the
 * live event desktop_blank (the server's half, and that no other page gets it:
 * backend/tests/test_v1012_desktop_window_blank.py); the page (auth.js) covers
 * itself at once with a blank in its theme's own background -- the --bg the
 * mode and palette in force give the body -- says it is drawn (POST
 * /api/desktop/blanked, with the nonce) two animation frames on, and keeps the
 * blank until the sign-in page replaces it. These cases answer the server facts
 * themselves -- a labelled mock of whether this page is the desktop window's
 * (window.downloadPulseWindow), of its live event stream carrying the event,
 * of the acknowledgement, of the session once it has ended and of the sign-in
 * page -- so the page's own behaviour is what they prove. */

const NONCE = 'blank-nonce-1';

async function open(page, {desktopWindow, deliver = false}) {
  const state = {ended: false, held: Promise.resolve(), acknowledged: [], stream: null};
  await page.route(url => url.pathname === '/ui-theme-bootstrap.js', async route => {
    const response = await route.fetch();
    route.fulfill({response, body: (await response.text())
      + (desktopWindow ? '\nwindow.downloadPulseDesktop = true;\nwindow.downloadPulseWindow = true;\n' : '')});
  });
  await page.route(url => url.pathname === '/api/settings/test-aria2',
    route => route.fulfill({status: 200, contentType: 'application/json', body: '{"ok":true}'}));
  await page.route(url => url.pathname === '/api/account/appearance', route => (route.request().method() === 'GET'
    ? route.fallback() : route.fulfill({status: 200, contentType: 'application/json', body: '{}'})));
  // The live event stream: held open, or (deliver) carrying the blank once.
  await page.route(url => url.pathname === '/api/events/stream', route => (deliver && !state.stream
    ? (state.stream = Date.now(), route.fulfill({status: 200, contentType: 'text/event-stream',
      body: `event: desktop_blank\ndata: ${JSON.stringify({nonce: NONCE})}\n\n`}))
    : new Promise(() => {})));
  await page.route(url => url.pathname === '/api/desktop/blanked', async route => {
    state.acknowledged.push({at: Date.now(), body: route.request().postDataJSON(),
      csrf: Boolean(route.request().headers()['x-csrf-token']),
      frames: await page.evaluate(() => window.__frames).catch(() => null)});
    route.fulfill({status: 200, contentType: 'application/json', body: '{"acknowledged":true}'});
  });
  // Once ended, the session answer is the 401 -- given only once ``state.held`` is released (B02).
  await page.route(url => url.pathname === '/api/auth/session', async route => {
    if (!state.ended) return route.fallback();
    await state.held;
    return route.fulfill({status: 401, contentType: 'application/json', body: '{"detail":"Not authenticated"}'});
  });
  await page.route(url => url.pathname === '/login', route => route.fulfill({
    status: 200, contentType: 'text/html',
    body: '<!doctype html><title>Sign in</title><main id="sign-in">Sign in</main>'}));
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.goto('/statistics');
  await expect(page.locator('#sidebar .nav-item[data-view="dashboard"]')).toBeAttached();
  return state;
}

// What the blank shows, against the theme's own --bg (resolved to rgb by the engine).
function blankFacts(page) {
  return page.evaluate(() => {
    const cover = document.getElementById('dp-window-blank');
    const probe = document.createElement('i');
    document.documentElement.appendChild(probe);
    probe.style.color = getComputedStyle(document.body).getPropertyValue('--bg').trim();
    const expected = getComputedStyle(probe).color;
    probe.remove();
    const box = cover && cover.getBoundingClientRect();
    return {
      present: Boolean(cover),
      cover: cover && getComputedStyle(cover).backgroundColor,
      canvas: getComputedStyle(document.documentElement).backgroundColor,
      expected,
      bodyDisplay: getComputedStyle(document.body).display,
      covers: Boolean(box) && box.left <= 0 && box.top <= 0 && box.right >= innerWidth && box.bottom >= innerHeight,
      top: cover && document.elementFromPoint(innerWidth / 2, innerHeight / 2) === cover,
    };
  });
}

async function blankNow(page) {
  await page.evaluate(nonce => {
    // Counts the frames drawn from the blank to its acknowledgement.
    window.__frames = 0;
    const count = () => { window.__frames += 1; requestAnimationFrame(count); };
    requestAnimationFrame(count);
    window.downloadPulseAuth.blankWindow(nonce);
  }, NONCE);
}

// A session read the page started may still be in flight when a test ends:
// the routes are lifted without failing on it.
test.afterEach(async ({page}) => { await page.unrouteAll({behavior: 'ignoreErrors'}); });

for (const [name, theme] of [['dark', null], ['light', {light: true}], ['an accent (Catppuccin Mocha)', {palette: 'catppuccin-mocha'}]]) {
  test(`B01: in ${name}, the blank is the theme's own background, opaque over everything, then acknowledged`, async ({page}) => {
    const state = await open(page, {desktopWindow: true});
    if (theme) {
      const applied = await page.evaluate(theme => {
        if (theme.light) window.DPTheme.setMode(true);
        if (theme.palette) window.DPTheme.choose(theme.palette);
        return {light: document.body.classList.contains('light'), palette: document.body.dataset.dpPalette || null};
      }, theme);
      expect(applied).toEqual({light: Boolean(theme.light), palette: theme.palette || null});
    }
    const before = await page.evaluate(() => getComputedStyle(document.body).getPropertyValue('--bg').trim());
    await blankNow(page);
    const facts = await blankFacts(page);
    expect(facts).toMatchObject({present: true, bodyDisplay: 'none', covers: true, top: true});
    expect(facts.cover).toBe(facts.expected);
    expect(facts.canvas).toBe(facts.expected);
    expect(facts.cover).not.toBe('rgba(0, 0, 0, 0)');
    if (theme && theme.light) expect(facts.cover).not.toBe('rgb(5, 8, 20)');            // never the dark one
    if (!theme) expect(facts.cover).toBe('rgb(5, 8, 20)');                              // DownloadPulse Dark's --bg
    expect(before).not.toBe('');
    await expect.poll(() => state.acknowledged.length).toBe(1);
    expect(state.acknowledged[0].body).toEqual({nonce: NONCE});
    expect(state.acknowledged[0].frames).toBeGreaterThanOrEqual(1);                     // drawn before it said so
  });
}

test('B02: the event on the live stream blanks the window\'s page and the blank stays until the sign-in page replaces it', async ({page}) => {
  const state = await open(page, {desktopWindow: true, deliver: true});
  await expect.poll(() => state.acknowledged.length, {timeout: 15000}).toBe(1);
  expect(state.acknowledged[0].body).toEqual({nonce: NONCE});
  console.log(`B02 event-to-acknowledgement: ${state.acknowledged[0].at - state.stream} ms (mocked stream, Chromium)`);
  await page.waitForTimeout(700);
  expect((await blankFacts(page)).present).toBe(true);                                // nothing took it away
  await page.evaluate(() => window.addEventListener('pagehide', () => {
    const cover = document.getElementById('dp-window-blank');
    sessionStorage.setItem('dp-left', JSON.stringify({cover: Boolean(cover),
      display: getComputedStyle(document.documentElement).display,
      body: getComputedStyle(document.body).display}));
  }));
  const before = await page.evaluate(() => history.length);
  // The check's own 401 path navigates this page away. Its answer is held until the call that asks
  // for it has returned: an evaluate still in flight when the page leaves loses its execution
  // context, and starting the check unawaited alone still raced it (ledger
  // br-desktop-window-signout-refresh-race; 1.0.18 Browser Runtime 50137264523). Ordered, not timed.
  let answer;
  state.held = new Promise(resolve => { answer = resolve; });
  state.ended = true;                                                                  // the lock, while hidden
  await page.evaluate(() => { void window.downloadPulseAuth.refreshSession({force: true}).catch(() => {}); });
  answer();
  await page.waitForURL(url => url.pathname === '/login');
  await expect(page.locator('#sign-in')).toBeVisible();
  // It left still blank (never the page, never a bare canvas), in place of the page in its history.
  expect(JSON.parse(await page.evaluate(() => sessionStorage.getItem('dp-left'))))
    .toEqual({cover: true, display: 'block', body: 'none'});
  expect(await page.evaluate(() => history.length)).toBe(before);
});

test('B03: a browser is never blanked: the event does nothing and nothing is acknowledged', async ({page}) => {
  const state = await open(page, {desktopWindow: false, deliver: true});
  await expect.poll(() => state.stream !== null, {timeout: 15000}).toBe(true);
  await page.evaluate(nonce => window.downloadPulseAuth.blankWindow(nonce), NONCE);
  await page.waitForTimeout(500);
  expect((await blankFacts(page)).present).toBe(false);
  expect(state.acknowledged).toEqual([]);
});

test('B04: shown again while still blank, the page asks the server: ended goes to sign-in, not ended is shown again', async ({page}) => {
  const state = await open(page, {desktopWindow: true});
  const show = () => page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', {value: 'visible', configurable: true});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  // Not ended (the lock failed): after the recheck delay the page is shown again as it was.
  await blankNow(page);
  await show();
  await page.waitForTimeout(500);
  expect((await blankFacts(page)).present).toBe(true);                                // not before the delay
  await expect.poll(async () => (await blankFacts(page)).present, {timeout: 5000}).toBe(false);
  expect(await page.evaluate(() => getComputedStyle(document.body).display)).not.toBe('none');
  // Ended: the sign-in page.
  await blankNow(page);
  state.ended = true;
  await show();
  await page.waitForURL(url => url.pathname === '/login', {timeout: 5000});
});
