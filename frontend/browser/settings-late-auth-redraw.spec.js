const { test, expect } = require('@playwright/test');

/* DownloadPulse 1.0.9: Settings draws from its /api/settings read; its
 * /api/auth/config answer draws the Authentication panel again, and only it
 * (1.0.15, load()). A late answer must not undo what the person did
 * meanwhile: the Services panel is the drawing they were using, a card they
 * opened stays open, and a press that straddles the answer still clicks.
 * Real server; only the auth read is held, then answered with SESSIONS. */

// The held answer's own fact: the Authentication panel's session count reads
// it only once that answer is drawn (its first drawing says 0).
const SESSIONS = 42;

async function openSettingsWithAuthHeld(page) {
  let releaseAuth;
  const held = new Promise(resolve => { releaseAuth = resolve; });
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname === '/api/auth/config', async route => {
    if (route.request().method() !== 'GET') return route.fallback();
    await held;
    return route.fulfill({json: {...await (await route.fetch()).json(), session_count: SESSIONS}});
  });
  await page.setViewportSize({width: 1440, height: 1000});
  await page.goto('/');
  await page.waitForFunction(() => typeof window.nav === 'function' && typeof window.loadSettings === 'function');
  await page.evaluate(() => window.nav(document.querySelector('#sidebar .nav-item[data-view="settings"]')));
  const panel = page.locator('#view-settings [data-panel="sources"]');
  await expect(panel).toBeAttached();
  await panel.evaluate(element => { element.dataset.drawnBeforeAuth = ''; });
  const disclosure = page.locator('#view-settings [data-panel="sources"] .dp-settings-disclosure:visible').first();
  await expect(disclosure).toHaveAttribute('aria-expanded', 'false');
  const controls = await disclosure.getAttribute('aria-controls');
  const redrawn = async () => {
    await expect(page.locator('#view-settings [data-panel="authentication"] [data-auth-session-count]')).toHaveText(String(SESSIONS));
    // The answer drew the Authentication panel alone: Services is the first drawing still.
    await expect(page.locator('#view-settings [data-panel="sources"][data-drawn-before-auth]')).toHaveCount(1);
  };
  const card = () => page.locator(`#view-settings .dp-settings-disclosure[aria-controls="${controls}"]`);
  return {releaseAuth, disclosure, redrawn, card};
}

test('a card opened before the authentication answer stays open after its redraw', async ({page}) => {
  const {releaseAuth, disclosure, redrawn, card} = await openSettingsWithAuthHeld(page);
  await disclosure.click();
  await expect(card()).toHaveAttribute('aria-expanded', 'true');
  releaseAuth();
  await redrawn();
  await expect(card()).toHaveAttribute('aria-expanded', 'true');
});

test('a press that straddles the authentication redraw still clicks', async ({page}) => {
  const {releaseAuth, disclosure, redrawn, card} = await openSettingsWithAuthHeld(page);
  const box = await disclosure.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  releaseAuth();
  // The answer arrives while the button is held: it is not drawn over the press.
  await page.waitForTimeout(500);
  await page.mouse.up();
  await redrawn();
  await expect(card()).toHaveAttribute('aria-expanded', 'true');
});
