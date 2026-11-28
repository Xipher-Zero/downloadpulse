const { test, expect } = require('@playwright/test');

/* DownloadPulse 1.0.9: Settings draws from its /api/settings read and draws
 * again, whole, when its /api/auth/config read answers (load()). A late
 * answer must not undo what the person did meanwhile: a card they opened
 * stays open, and a press that straddles the redraw still clicks. Real
 * server; only the auth read is held, then released. */

async function openSettingsWithAuthHeld(page) {
  let releaseAuth;
  const held = new Promise(resolve => { releaseAuth = resolve; });
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname === '/api/auth/config', async route => {
    if (route.request().method() === 'GET') await held;
    return route.fallback();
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
  const redrawn = () => expect(page.locator('#view-settings [data-panel="sources"]:not([data-drawn-before-auth])')).toBeAttached();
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
