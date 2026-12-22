const { test, expect } = require('@playwright/test');

/* A file's own status badge in Details explains itself (the application's one
 * tooltip, on hover and on keyboard focus), from the facts the server states
 * about THAT file: never the transfer's, never another file's. Served payload. */

const file = (id, status, presentation, extra = {}) => ({
  id, presentation_id: `artifact:${id}`, artifact_id: id, filename: `file-${id}.bin`, size_bytes: 1024, status,
  presentation_status: presentation[0], presentation_label: presentation[1], presentation_badge_status: presentation[2],
  relationship: 'native', verification_state: 'verified', candidate_count: 1, ...extra});
const FILES = [
  file(1, 'error', ['requires_attention', 'Requires attention', 'error'],
    {quiescence_reason: 'recovery_exhausted', recovery_action: 'wait_for_operator', recovery_reason: 'recovery_budget_exhausted', wake_condition: 'operator_retry'}),
  file(2, 'pending', ['waiting_for_provider', 'Waiting for provider', 'pending'], {quiescence_reason: 'provider_quota'}),
  file(3, 'error', ['failed', 'Failed', 'error']),
  file(4, 'error', ['requires_attention', 'Requires attention', 'error']),               // no reason recorded
  file(5, 'error', ['requires_attention', 'Requires attention', 'error'], {quiescence_reason: 'a_reason_from_later'}),
  file(6, 'completed', ['completed', 'Done', 'completed']),
  file(7, 'completed', ['completed', 'Done', 'completed'], {relationship: 'contributed', contributing_transfer_id: 9}),
  file(8, 'something_new', ['something_new', 'Something New', 'pending']),
  {...file(9, 'unverified', ['unverified', 'Unverified', 'pending']), artifact_id: null, relationship: 'unverified',
    verification_state: 'unverified', unverified_reason: 'sampler_unavailable'},
  {...file(10, 'error', ['failed', 'Failed', 'error']), artifact_id: null, relationship: 'failed', failure_reason: 'not_found'},
];
const SAYS = {
  1: 'Automatic recovery attempts exhausted. Manual intervention is required.',
  2: 'Waiting because the service for this file has used up its quota.',
  3: 'This file stopped before it finished downloading.',
  4: 'DownloadPulse stopped working on this file and needs your attention.',
  5: 'DownloadPulse stopped working on this file and needs your attention.',
  6: 'This file has finished downloading.',
  7: 'This file has finished downloading.',
  9: 'Equivalence unproven: sampler_unavailable',
  10: 'Source failed: not_found',
};

async function open(page) {
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({status: 200, contentType: 'text/css', body: ''}));
  await page.route(url => url.pathname === '/api/torrents/990', route => route.fulfill({json: {
    id: 990, name: 'Two reasons', status: 'error', progress: 10, size_bytes: 1024, source: 'direct_link', hash: '',
    created_at: '2026-01-01T00:00:00Z', files: FILES, file_presentations: FILES, source_outcomes: [], events: [], executors: [],
    route_attempts: [],
    presentation_status: 'requires_attention', presentation_label: 'Requires attention', presentation_badge_status: 'error',
    quiescence_reason: 'recovery_exhausted'}}));
  await page.goto('/');
  await page.evaluate(() => showDetail(990));
  await expect(page.locator('tr.dp-detail-file-row')).toHaveCount(FILES.length);
}
const badge = (page, id) => page.locator(`tr.dp-detail-file-row[data-dp-row-id="artifact:${id}"] .badge`);
const tip = page => page.locator('#dp-tooltip');

test('each file\'s badge explains that file\'s own status, and existing reasons stay as they were', async ({page}) => {
  await open(page);
  for (const [id, words] of Object.entries(SAYS)) {
    await badge(page, id).scrollIntoViewIfNeeded();
    await badge(page, id).hover();
    await expect(tip(page), `file ${id}`).toBeVisible();
    await expect(tip(page), `file ${id}`).toHaveText(words);
    if (id === '1' && process.env.DP_EVIDENCE_DIR) await page.screenshot({path: `${process.env.DP_EVIDENCE_DIR}/details-exhausted-tooltip.png`});
    await page.mouse.move(2, 2);
    await expect(tip(page)).toBeHidden();
  }
  // A status it has no words for keeps its label and claims nothing.
  await expect(badge(page, 8)).toHaveText('Something New');
  await expect(badge(page, 8)).toHaveAttribute('data-tooltip', 'Something New');
  // One badge a row, nothing beside it, no raw reason on the page.
  for (const {id} of FILES) await expect(badge(page, id)).toHaveCount(1);
  await expect(page.locator('#modal-body')).not.toContainText('recovery_exhausted');
  await expect(page.locator('#modal-body')).not.toContainText('Manual intervention');
});

test('the keyboard reaches an explained problem, and a finished file is no stop', async ({page}) => {
  await open(page);
  await badge(page, 1).focus();
  await page.keyboard.press('Tab');
  await expect(badge(page, 2)).toBeFocused();
  await expect(tip(page)).toHaveText(SAYS[2]);
  await expect(badge(page, 2)).toHaveAttribute('aria-describedby', /dp-tooltip/);
  await expect(badge(page, 6)).not.toHaveAttribute('tabindex', /.*/);
});
