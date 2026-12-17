const { test, expect } = require('@playwright/test');

/* What Ready and Done mean, where they are shown (UX-04), and the status
 * words' Help from the lists that show them (UX-05).
 *
 * - The Ready and Done badges (and their handheld glyphs) on Dashboard's
 *   Download Activity and on Downloads carry one sentence each, summarising
 *   the Field Manual's definitions (How It Works -> What the status words
 *   mean), as their DP tooltip -- on hover whether or not the label is shown,
 *   and on a tap, which then opens nothing. Every other status keeps its words.
 * - The full definitions stay in Help, which one help chip (the Settings
 *   chip) opens from each list: Download Activity's at its header's end at
 *   every width; Downloads' in its header's upper-right corner where the
 *   header has room for it (1280px), not drawn narrower (320, 780px). Search
 *   keeps its whole row, nothing moves and nothing overflows.
 * The expected words are written out here, not read from the catalog. Mocked
 * rows: no backend state is read or written. */

const READY = 'Waiting for a free place under Maximum Concurrent Downloads.';
const DONE = 'This download is finished.';
const READY_HELP = 'Ready, Queued, Waiting for execution slot: ready, but waiting for a free place under Maximum Concurrent Downloads.';
const DONE_HELP = 'Done: finished. Completed with errors or Partial: finished, but some files did not arrive. '
  + 'Consolidated: merged into another download proven to be the same thing. Consolidated · Match pending: merged, '
  + 'but not yet proven to be the same thing; a later check is scheduled to decide it, and nothing was downloaded for '
  + 'it yet. Consolidated · Unverified: DownloadPulse could not prove it is the same thing and is not waiting on a '
  + 'scheduled check to decide it, so nothing was downloaded for it yet; Retry on its unverified source in the other '
  + 'download\'s details checks again.';
const TITLE = 'What the status words mean';
const PROGRESS_TITLE = 'Understanding download progress';
const PROGRESS_CAPTIONS = ['Verified progress, with in-flight activity beneath it', 'In-flight activity, nothing verified yet',
  'An estimated figure'];

function row(id, status, label, extra = {}) {
  return {id, name: `Row ${id}`, status, presentation_status: status, presentation_label: label,
    presentation_badge_status: status, attention_required: false, progress: status === 'completed' ? 100 : 40,
    active_execution_progress: null, active_execution_basis: null, size_bytes: 1000, source: 'magnet',
    hash: 'a1b2c3d4e5f60718293a4b5c6d7e8f90', label: '', created_at: '2026-11-28T22:54:00Z',
    current_source_identity: {kind: 'magnet'}, providers: [], historical_providers: [], delivering_provider_ids: [],
    input_required: null, acquisition_eta: null, access: {destroy: true}, queue_member: false, ...extra};
}
const ITEMS = [row(9901, 'ready', 'Ready', {queue_member: true}), row(9902, 'completed', 'Done'),
  row(9903, 'downloading', 'Downloading', {queue_member: true})];

async function open(page, width) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname === '/api/torrents', route => route.fulfill({status: 200, contentType: 'application/json',
    body: JSON.stringify({items: ITEMS, total: ITEMS.length})}));
  await page.setViewportSize({width, height: 900});
  await page.goto('/');
  await page.waitForFunction(() => typeof window.nav === 'function' && window.DPSettingsHelp && window.DPSettingsPage);
  await page.evaluate(() => loadRecent());
  await expect(page.locator('#dash-tbody tr[data-torrent-id="9902"]')).toBeVisible();
  // Details is not this case's subject: count what would open it.
  await page.evaluate(() => { window.__details = []; window.showDetail = id => window.__details.push(id); });
}
async function view(page, name) {
  await page.evaluate(v => nav(document.querySelector(`[data-view="${v}"]`)), name);
  await expect(page.locator(`#view-${name}`)).toHaveClass(/\bactive\b/);
  if (name === 'torrents') await expect(page.locator('#t-tbody tr[data-torrent-id="9902"]')).toBeVisible();
}
const tooltip = page => page.locator('#dp-tooltip');
async function hover(page, selector) {
  await page.mouse.move(2, 2);
  await expect(tooltip(page)).toBeHidden();
  await page.locator(selector).hover();
  await expect(tooltip(page)).toBeVisible();
  return tooltip(page).textContent();
}

test('Ready and Done say their Help definitions on both lists; other statuses keep their words', async ({page}) => {
  await open(page, 1280);
  for (const [name, body] of [['dashboard', '#dash-tbody'], ['torrents', '#t-tbody']]) {
    await view(page, name);
    const badge = id => page.locator(`${body} tr[data-torrent-id="${id}"] [data-role="transfer-status"] .badge`);
    for (const [id, text] of [['9901', READY], ['9902', DONE]]) {
      await expect(badge(id), `${name} ${id}`).toHaveAttribute('data-tooltip', text);
      await expect(badge(id)).toHaveAttribute('data-tooltip-touch', '');
      expect(await badge(id).getAttribute('data-tooltip-label')).toBeNull();
      // The label stays the status's own word and stays shown.
      await expect(badge(id).locator('.dp-status-label')).toBeVisible();
    }
    await expect(badge('9901').locator('.dp-status-label')).toHaveText('Ready');
    await expect(badge('9902').locator('.dp-status-label')).toHaveText('Done');
    // Downloading is unchanged: its words, only while its label is not shown.
    await expect(badge('9903')).toHaveAttribute('data-tooltip', 'Downloading');
    await expect(badge('9903')).toHaveAttribute('data-tooltip-label', '.dp-status-label');
    expect(await badge('9903').getAttribute('data-tooltip-touch')).toBeNull();
    // Hovered with its label shown, the definition is said.
    expect(await hover(page, `${body} tr[data-torrent-id="9901"] [data-role="transfer-status"] .badge`)).toBe(READY);
    expect(await hover(page, `${body} tr[data-torrent-id="9902"] [data-role="transfer-status"] .badge`)).toBe(DONE);
  }
  // The Field Manual keeps the whole definitions the sentences summarise.
  await page.evaluate(() => nav(document.querySelector('[data-view="help"]')));
  await page.evaluate(() => window.DPHelpPage.activateTab('howitworks'));
  const manual = await page.locator('#view-help li[data-i18n^="help.howitworks.what_status_words."]').allTextContents();
  expect(manual).toContain(READY_HELP);
  expect(manual).toContain(DONE_HELP);
});

test.describe('on a touch screen', () => {
  test.use({hasTouch: true});

  test('a tap on Done or Ready shows its definition and opens nothing; a second tap opens the row', async ({page}) => {
    await open(page, 320);
    // The handheld Transfer Summary leads its line with the status glyph.
    const glyph = id => page.locator(`#dash-tbody tr[data-torrent-id="${id}"] .dp-status-glyph`);
    await expect(glyph('9902')).toBeVisible();
    await expect(glyph('9902')).toHaveAttribute('aria-label', 'Done');
    await glyph('9902').tap();
    await expect(tooltip(page)).toBeVisible();
    await expect(tooltip(page)).toHaveText(DONE);
    // Inside the viewport, no horizontal scroll.
    const box = await tooltip(page).boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(8);
    expect(box.x + box.width).toBeLessThanOrEqual(320 - 8);
    expect(await page.evaluate(() => window.__details)).toEqual([]);
    // While shown, a tap on it is an ordinary use: the row opens.
    await glyph('9902').tap();
    await expect.poll(() => page.evaluate(() => window.__details)).toEqual([9902]);

    await view(page, 'torrents');
    const ready = page.locator('#t-tbody tr[data-torrent-id="9901"] .dp-status-glyph');
    await expect(ready).toHaveAttribute('aria-label', 'Ready');
    await ready.tap();
    await expect(tooltip(page)).toHaveText(READY);
    expect(await page.evaluate(() => window.__details)).toEqual([9902]);
  });
});

const DOWNLOADS_CHIP_SHOWN = {320: false, 780: false, 1280: true};
for (const width of [320, 780, 1280]) {
  test(`each list's help chip opens the status words and moves nothing at ${width}px`, async ({page}) => {
    await open(page, width);
    for (const [name, chipName] of [['dashboard', 'Help: Download Activity'], ['torrents', 'Help: Downloads']]) {
      await view(page, name);
      const chips = page.locator(`#view-${name} [data-settings-help="download-status"]`);
      await expect(chips, name).toHaveCount(1);
      const chip = chips.first();
      // Both chips are their card header's own; none is in Downloads' Search row.
      const header = name === 'dashboard' ? '#dash-activity-card > .card-header' : '#view-torrents > .card > .card-header';
      await expect(page.locator(`${header} [data-settings-help]`)).toHaveCount(1);
      await expect(page.locator('#view-torrents .ev-search-row [data-settings-help]')).toHaveCount(0);
      // What the chip costs the card: every other box, with the chip drawn and without it.
      const cost = await chip.evaluate(node => {
        const card = node.closest('.card');
        const boxes = () => [...card.querySelectorAll('.card-title, .ftab, button, input, select')]
          .filter(el => el !== node && !node.contains(el) && el.getClientRects().length)
          .map(el => { const b = el.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.top), Math.round(b.width)].join(); });
        const shown = boxes();
        node.style.setProperty('display', 'none', 'important');
        const bare = boxes();
        node.style.removeProperty('display');
        const copy = card.querySelector('.dp-downloads-heading-copy');
        return {moved: shown.filter((box, i) => box !== bare[i]).length, same: shown.length === bare.length,
          wordingFits: copy ? copy.scrollWidth <= copy.clientWidth : true};
      });
      if (name === 'torrents' && !DOWNLOADS_CHIP_SHOWN[width]) {
        // No room beside the header's wording: not drawn, and nothing gives way.
        await expect(chip).toBeHidden();
        expect(cost.moved, `${width}`).toBe(0);
        continue;
      }
      await expect(chip).toBeVisible();
      await expect(chip).toHaveAccessibleName(chipName);
      await expect(chip).toHaveAttribute('data-tooltip', chipName);
      const geometry = await chip.evaluate(node => {
        const r = el => el.getBoundingClientRect();
        const chipBox = r(node);
        const header = node.closest('.card-header');
        const others = [...header.querySelectorAll('button, input, select, .card-title, .ftab')]
          .filter(el => el !== node && !node.contains(el) && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
        return {
          inside: chipBox.left >= r(header).left - 0.5 && chipBox.right <= r(header).right + 0.5,
          trailing: others.every(el => r(el).right <= chipBox.left + 0.5),
          overlaps: others.filter(el => { const o = r(el); return o.width && o.right > chipBox.left + 0.5 && o.left < chipBox.right - 0.5
            && o.bottom > chipBox.top + 0.5 && o.top < chipBox.bottom - 0.5; }).map(el => el.className || el.id),
          overflow: document.documentElement.scrollWidth - window.innerWidth,
        };
      });
      expect(geometry.inside, `${name} ${width}`).toBe(true);
      expect(geometry.trailing, `${name} ${width}`).toBe(true);     // the header's upper-right corner
      expect(geometry.overlaps, `${name} ${width}`).toEqual([]);
      expect(geometry.overflow, `${name} ${width}`).toBeLessThanOrEqual(0);
      expect(cost.same).toBe(true);
      expect(cost.wordingFits, `${name} ${width}`).toBe(true);       // Downloads keeps its full wording beside it
      await chip.click();
      const dialog = page.locator('.dp-settings-help-dialog');
      await expect(dialog).toBeVisible();
      await expect(dialog.locator('.dp-modal-title')).toHaveText(TITLE);
      // The status words are the topic's first section: exactly the Field Manual's ten.
      const sections = dialog.locator('.dp-settings-help-section');
      const items = await sections.nth(0).locator('.dp-settings-help-list li').allTextContents();
      expect(items).toHaveLength(10);
      expect(items[1]).toBe(READY_HELP);
      expect(items[8]).toBe(DONE_HELP);
      // 1.0.15 WS1 (D02): then "Understanding download progress", its own five
      // explanations and the progress owner's three illustrations, never counted as status words.
      const progress = sections.nth(1);
      await expect(progress.locator('.dp-settings-help-heading')).toHaveText(PROGRESS_TITLE);
      await expect(progress.locator('.dp-settings-help-list li')).toHaveCount(5);
      await expect(progress.locator('figure.dp-help-progress-example figcaption')).toHaveText(PROGRESS_CAPTIONS);
      await expect(sections).toHaveCount(2);
      await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
      await expect(chip).toBeFocused();
    }
  });
}
