const { expect } = require('@playwright/test');

/* The page shown in a real locale, for a case whose subject is that locale's
 * layout or wording, not the delivery of its catalog.
 *
 * The candidate's own catalog asset (/i18n/<tag>.js, served by the server
 * under test) is loaded first and registers itself through the page's
 * registration entry (window.DPI18nCatalog) -- the same script the page
 * would load. Only then does the case ask for the locale, so the product's
 * locale transition (DPI18n.setLocale: direction, render,
 * downloadpulse:locale-changed) runs as it always does, and no longer
 * depends on the catalog arriving inside ui-i18n.js's catalog timeout
 * (CATALOG_TIMEOUT_MS). A server-side delay then slows the case instead of
 * silently turning it into an English case (Browser Runtime 50149545022,
 * activity-log-by-item.spec.js:220 at 390px (ar); ledger family
 * br-1018-ar-catalog-timeout-under-server-stall).
 *
 * Nothing here sets the document's direction or language: the transition
 * does, and the locale it reports showing must be the one asked for.
 * Catalog delivery, its timeout and its fallback keep their own live cases
 * (localization-foundation.spec.js, localization-locale.spec.js). */
async function showLocale(page, tag, dir) {
  await page.addScriptTag({url: `/i18n/${tag}.js`});
  expect(await page.evaluate(([tag, dir]) => window.DPI18n.setLocale(tag, {catalog: `/i18n/${tag}.js`, dir}), [tag, dir]),
    `the page is shown in ${tag}`).toBe(tag);
}

module.exports = { showLocale };
