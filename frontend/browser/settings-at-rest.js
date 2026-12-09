const { expect } = require('@playwright/test');

/* The Settings page at rest: a tab (or sidebar) choice slides its surface
 * (DPMotion.slide on #content and on the Settings deck, .dp-settings-scroll,
 * both kept surfaces with no inert copy), and that surface is marked
 * .dp-motion-surface from the commit until the slide's end() releases it.
 * At rest: no surface marked, no copy left, and no script animation (the
 * slide's own, Element.animate) still pending, paused or running in the deck. */
async function settingsAtRest(page) {
  await expect.poll(() => page.evaluate(() => {
    const scroller = document.querySelector('#view-settings .dp-settings-scroll:not(.dp-motion-still)');
    if (!scroller || document.querySelector('.dp-motion-surface, .dp-motion-still')) return false;
    return scroller.getAnimations({subtree: true})
      .filter(motion => !(motion instanceof CSSAnimation) && !(motion instanceof CSSTransition))
      .every(motion => motion.playState === 'finished' || motion.playState === 'idle');
  }), 'the Settings slide has ended').toBe(true);
}

module.exports = { settingsAtRest };
