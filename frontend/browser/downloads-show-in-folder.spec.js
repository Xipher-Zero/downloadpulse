const { test, expect } = require('@playwright/test');

/* DP 1.0.12 V10: a completed download's Show in folder row action is always
 * its folder glyph alone -- at every width and in every language -- in the
 * row actions' icon-only footprint (36x36, the 15px glyph), beside Remove
 * with the row's own gap. The localized "Show in folder" stays its name
 * (aria-label) and its DP tooltip. Remove is unchanged (labelled in a
 * table 1166px or wider, its glyph alone in a compact one). Mocked rows: no
 * backend state is read or written. */

const KEY = 'transfer.action.show_in_folder';

function row(id, o) {
  return {
    id, name: `Completed.Download.${id}.mkv`, status: 'completed', presentation_status: 'completed', presentation_label: 'Done',
    presentation_badge_status: 'completed', attention_required: false, progress: 100, active_execution_progress: null,
    active_execution_basis: null, size_bytes: 147.6 * 1024 ** 2, source: 'link', hash: '', label: '',
    created_at: '2026-11-28T23:50:00Z', current_source_identity: {kind: 'link'}, providers: [], historical_providers: [],
    delivering_provider_ids: [], input_required: null, acquisition_eta: null, access: {destroy: true}, queue_member: false,
    reveal_available: true, ...o,
  };
}

const ITEMS = [row(9901), row(9902, {name: 'DownloadPulse-1.0.8-macos-arm64.dmg'})];

async function open(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route('**/api/torrents**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname !== '/api/torrents') return route.fallback();
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({items: ITEMS, total: ITEMS.length})});
  });
  await page.setViewportSize({width: 1280, height: 900});
  await page.goto('/');
  await page.evaluate(async () => {
    nav(document.querySelector('#sidebar .nav-item[data-view="torrents"]'));
    await loadTorrents();
  });
  await expect(page.locator('#t-tbody tr[data-torrent-id="9901"] .dp-downloads-reveal')).toBeVisible();
}

async function resize(page, width) {
  await page.setViewportSize({width, height: 900});
  await page.waitForFunction(() =>
    document.getElementById('sidebar').getAnimations().every(animation => animation.playState !== 'running'));
  await page.waitForTimeout(200);
}

async function setLocale(page, locale) {
  if (locale !== 'en') {
    await page.evaluate(code => window.DPI18n.setLocale(code, {catalog: `/i18n/${code}.js`, dir: code === 'ar' ? 'rtl' : 'ltr'}), locale);
  }
  await page.evaluate(() => loadTorrents());
  const expected = await page.evaluate(key => window.DPI18n.t(key), KEY);
  await expect(page.locator('#t-tbody tr[data-torrent-id="9901"] .dp-downloads-reveal')).toHaveAttribute('aria-label', expected);
  return expected;
}

const measure = page => page.evaluate(() => {
  const button = document.querySelector('#t-tbody tr[data-torrent-id="9901"] .dp-downloads-reveal');
  const remove = button.parentElement.querySelector('.dp-downloads-remove');
  const label = button.querySelector('[data-dp-icon-label]');
  const icon = button.querySelector('.dp-row-action-icon');
  const r = node => node.getBoundingClientRect();
  const b = r(button), m = r(remove), l = r(label), i = r(icon);
  const labelStyle = getComputedStyle(label), iconStyle = getComputedStyle(icon);
  const inside = rect => rect.left >= b.left - 0.5 && rect.right <= b.right + 0.5 && rect.top >= b.top - 0.5 && rect.bottom <= b.bottom + 0.5;
  return {
    width: Math.round(b.width * 10) / 10, height: Math.round(b.height * 10) / 10,
    removeWidth: Math.round(m.width), removeLabelShown: Number(getComputedStyle(remove.querySelector('[data-dp-icon-label]')).opacity) > 0.5
      && r(remove.querySelector('[data-dp-icon-label]')).width > 1,
    labelHidden: Number(labelStyle.opacity) === 0 && l.width <= 1 && l.height <= 1,
    glyph: icon.getAttribute('data-dp-lucide'), glyphShown: iconStyle.display !== 'none' && i.width >= 14 && i.height >= 14,
    glyphInside: inside(i), labelInside: inside(l),
    overflow: button.scrollWidth > button.clientWidth + 0.5 || button.scrollHeight > button.clientHeight + 0.5,
    gap: Math.round(Math.max(m.left - b.right, b.left - m.right) * 10) / 10,
    rowGap: parseFloat(getComputedStyle(button.parentElement).columnGap),
    tooltip: button.getAttribute('data-tooltip'), title: button.getAttribute('title'),
  };
});

test('V10: Show in folder is always its folder glyph alone, named and tooltipped "Show in folder", one size in en, de and ar at 1560, 1280 and 780', async ({page}) => {
  await open(page);
  const sizes = new Set();
  for (const locale of ['en', 'de', 'ar']) {
    const expected = await setLocale(page, locale);
    // 1560: a table wider than 1166px, whose other row actions show their
    // labels (the operator's macOS case); 1280 and 780: compact tables.
    for (const width of [1560, 1280, 780]) {
      await resize(page, width);
      const where = `${locale} at ${width}px`;
      const button = page.locator('#t-tbody tr[data-torrent-id="9901"] .dp-downloads-reveal');
      await expect(button, where).toBeVisible();
      await expect(button, where).toHaveAccessibleName(expected);
      const m = await measure(page);
      expect(m.labelHidden, `${where}: no visible text`).toBe(true);
      expect([m.glyph, m.glyphShown, m.glyphInside], `${where}: the folder glyph, inside its button`).toEqual(['folder', true, true]);
      expect([m.overflow, m.labelInside], `${where}: nothing overflows`).toEqual([false, true]);
      expect([m.width, m.height], `${where}: the icon-only row button footprint`).toEqual([36, 36]);
      expect(m.tooltip, `${where}: DP tooltip`).toBe(expected);
      expect(Math.abs(m.gap - m.rowGap), `${where}: beside Remove with the row gap (${m.gap} vs ${m.rowGap})`).toBeLessThanOrEqual(0.5);
      sizes.add(`${m.width}x${m.height}`);
      // Remove is unchanged: labelled (72px) in a wide table, its glyph alone (36px) in a compact one.
      expect(m.removeWidth, `${where}: Remove unchanged`).toBe(m.removeLabelShown ? 72 : 36);
      if (width === 1560) expect(m.removeLabelShown, `${where}: Remove keeps its label in a wide table`).toBe(true);
    }
  }
  expect([...sizes]).toEqual(['36x36']);
});

test('V10: the DP tooltip says "Show in folder" on hover and keyboard focus is visible', async ({page}) => {
  await open(page);
  const button = page.locator('#t-tbody tr[data-torrent-id="9901"] .dp-downloads-reveal');
  await page.mouse.move(2, 2);
  await button.hover();
  await page.waitForTimeout(600);                  // past the tooltip owner's hover delay
  await expect.poll(() => page.evaluate(() => {
    const tip = document.getElementById('dp-tooltip');
    return tip && !tip.hidden ? tip.textContent : null;
  })).toBe('Show in folder');
  await page.mouse.move(2, 2);
  await button.focus();
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Tab');
  await expect(button).toBeFocused();
  const ring = await button.evaluate(node => {
    const s = getComputedStyle(node);
    return {matches: node.matches(':focus-visible'), outline: s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0, shadow: s.boxShadow !== 'none'};
  });
  expect(ring.matches && (ring.outline || ring.shadow), JSON.stringify(ring)).toBe(true);
});
