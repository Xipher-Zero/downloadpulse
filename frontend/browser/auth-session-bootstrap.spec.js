const { test, expect } = require('@playwright/test');

// These cases prove what the 401 path alone does. A (re)connected live pulse
// re-reads the session too (auth.js), so their pages' pulse never connects:
// the request is held, unanswered, and nothing else re-reads the session.
const holdPulse = page => page.route('**/api/events/stream', () => {});

async function waitForSessionBootstrap(page) {
  await expect.poll(() => page.evaluate(() => window.downloadPulseAuth?.session() !== null)).toBeTruthy();
}

// A session read the page started may still be in flight when a test ends:
// the routes are lifted without failing on it.
test.afterEach(async ({page}) => { await page.unrouteAll({behavior: 'ignoreErrors'}); });

test('unrelated application 401 does not redirect an open-mode browser to login', async ({ page }) => {
  let loginRequests = 0;
  let sessionRequests = 0;

  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/login') loginRequests += 1;
    if (url.pathname === '/api/auth/session') sessionRequests += 1;
  });

  await page.route('**/api/bootstrap-401-probe', route => route.fulfill({
    status: 401,
    contentType: 'application/json',
    body: JSON.stringify({detail: 'Endpoint-specific authorization failure'}),
  }));

  await holdPulse(page);
  await page.goto('/');
  await waitForSessionBootstrap(page);
  expect(await page.evaluate(() => window.downloadPulseAuth.session().authenticated)).toBe(false);

  const sessionsBeforeProbe = sessionRequests;
  const status = await page.evaluate(async () => {
    const response = await window.downloadPulseAuth.fetch('/api/bootstrap-401-probe');
    return response.status;
  });

  expect(status).toBe(401);
  await expect.poll(() => sessionRequests).toBeGreaterThan(sessionsBeforeProbe);
  await page.waitForTimeout(150);
  expect(loginRequests).toBe(0);
  expect(new URL(page.url()).pathname).toBe('/');
  expect(await page.evaluate(() => window.downloadPulseAuth.session().authenticated)).toBe(false);
});

test('application 401 still redirects when canonical session confirmation reports expiration', async ({ page }) => {
  let sessionExpired = false;

  await page.route('**/api/auth/session', async route => {
    if (sessionExpired) {
      return route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({detail: 'Unauthorized'}),
      });
    }
    // The real authority (account, role, generation) this page was composed
    // for, so only the session facts under test differ.
    const authority = await (await route.fetch()).json();
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ...authority,
        authenticated: true,
        mechanism: 'password_session',
        subject: 'operator',
        display_name: 'operator',
        csrf_token: 'browser-test-csrf',
        session_expires_in_seconds: 3600,
      }),
    });
  });

  await page.route('**/api/bootstrap-expired-probe', route => route.fulfill({
    status: 401,
    contentType: 'application/json',
    body: JSON.stringify({detail: 'Unauthorized'}),
  }));

  await page.route('**/login**', route => route.fulfill({
    status: 200,
    contentType: 'text/html',
    body: '<!doctype html><title>Login test target</title>',
  }));

  await holdPulse(page);
  await page.goto('/');
  await waitForSessionBootstrap(page);
  expect(await page.evaluate(() => window.downloadPulseAuth.session().authenticated)).toBe(true);

  sessionExpired = true;
  // The expected outcome is a navigation to /login, which can end the page before
  // an awaited answer returns: start the request and follow the URL instead.
  // The redirect can come before even this evaluate returns (a fast runner): the context it
  // ran in is then gone, which is that same expected navigation, not a failure.
  await page.evaluate(() => { window.downloadPulseAuth.fetch('/api/bootstrap-expired-probe').catch(() => {}); })
    .catch(error => {
      if (!/Execution context was destroyed|navigation/i.test(String(error))) throw error;
    });

  await expect(page).toHaveURL(/\/login\?next=/);
});
