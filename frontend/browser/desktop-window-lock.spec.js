const { test, expect } = require('@playwright/test');

/* 1.0.12 MAC-04: the desktop window's sign-in ends when it is closed to the
 * tray (the server's half: backend/tests/test_v1012_desktop_window_lock.py),
 * and nothing it showed signed in may come back before the password. The
 * page's half (auth.js): in the desktop window's own page, an ended session
 * leaves for the sign-in page concealed and in place of the page in its
 * history, and a page restored from the back/forward cache is concealed and
 * loaded again. A browser keeps its own behaviour. These cases answer the
 * server facts themselves -- a labelled mock of whether this page is the
 * desktop window's (the first-paint script's window.downloadPulseWindow), of
 * the session answer once it has ended, and of the sign-in page -- so the
 * page's own behaviour is what they prove. */

async function open(page, {desktopWindow}) {
  const state = {ended: false, held: Promise.resolve()};
  await page.route(url => url.pathname === '/ui-theme-bootstrap.js', async route => {
    const response = await route.fetch();
    route.fulfill({response, body: (await response.text())
      + (desktopWindow ? '\nwindow.downloadPulseDesktop = true;\nwindow.downloadPulseWindow = true;\n' : '')});
  });
  await page.route(url => url.pathname === '/api/settings/test-aria2',
    route => route.fulfill({status: 200, contentType: 'application/json', body: '{"ok":true}'}));
  // Once ended, the session answer is the 401 -- given only once ``state.held`` is released (endSession).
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
  // What the page showed as it left: kept across the navigation (same origin).
  await page.evaluate(() => window.addEventListener('pagehide', () => {
    sessionStorage.setItem('dp-left-display', getComputedStyle(document.documentElement).display);
  }));
  return state;
}

async function endSession(page, state) {
  // The check's own 401 path navigates this page away. Its answer is held until the call that asks
  // for it has returned: an evaluate still in flight when the page leaves loses its execution
  // context, and starting the check unawaited alone still raced it (ledger
  // br-desktop-window-signout-refresh-race; 1.0.18 Browser Runtime 50137264523). Ordered, not timed.
  let answer;
  state.held = new Promise(resolve => { answer = resolve; });
  state.ended = true;
  await page.evaluate(() => { void window.downloadPulseAuth.refreshSession({force: true}).catch(() => {}); });
  answer();
  await page.waitForURL(url => url.pathname === '/login');
  await expect(page.locator('#sign-in')).toBeVisible();
}

// A session read the page started may still be in flight when a test ends:
// the routes are lifted without failing on it.
test.afterEach(async ({page}) => { await page.unrouteAll({behavior: 'ignoreErrors'}); });

test('L01: in the desktop window an ended session leaves concealed, in place of the page in its history', async ({page}) => {
  const state = await open(page, {desktopWindow: true});
  const before = await page.evaluate(() => history.length);
  await endSession(page, state);
  expect(new URL(page.url()).searchParams.get('next')).toBe('/statistics');
  expect(await page.evaluate(() => history.length)).toBe(before);           // replaced, not added
  expect(await page.evaluate(() => sessionStorage.getItem('dp-left-display'))).toBe('none');
  // Back goes to what was there before the application's page, never to it.
  await page.goBack().catch(() => {});
  expect(new URL(page.url()).pathname).not.toBe('/statistics');
});

test('L02: a browser keeps its own sign-out: the page stays in its history, nothing concealed', async ({page}) => {
  const state = await open(page, {desktopWindow: false});
  const before = await page.evaluate(() => history.length);
  await endSession(page, state);
  expect(await page.evaluate(() => history.length)).toBe(before + 1);
  expect(await page.evaluate(() => sessionStorage.getItem('dp-left-display'))).not.toBe('none');
});

test('L03: in the desktop window a page restored from the back/forward cache is concealed and loaded again', async ({page}) => {
  await open(page, {desktopWindow: true});
  const reloaded = page.waitForEvent('framenavigated');
  const concealed = await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
    return getComputedStyle(document.documentElement).display;
  });
  expect(concealed).toBe('none');
  await reloaded;
  await expect(page.locator('#sidebar .nav-item[data-view="dashboard"]')).toBeAttached();
  // An ordinary show (not from the cache) does nothing.
  const display = await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: false}));
    return getComputedStyle(document.documentElement).display;
  });
  expect(display).not.toBe('none');
});

test('L04: a browser restored from the back/forward cache is left as it is', async ({page}) => {
  await open(page, {desktopWindow: false});
  let navigated = false;
  page.on('framenavigated', () => { navigated = true; });
  const display = await page.evaluate(() => {
    window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
    return getComputedStyle(document.documentElement).display;
  });
  await page.waitForTimeout(500);
  expect(display).not.toBe('none');
  expect(navigated).toBe(false);
});
