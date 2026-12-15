const { expect } = require('@playwright/test');

/* Motion has ended: every finite animation (Element.animate, CSS transitions
 * and animations) in the scope is finished or idle. A motion that was
 * superseded -- cancelled by a newer one, or a CSS transition retargeted while
 * it ran -- is idle: its successor is what is waited for. Awaiting each
 * animation's `finished` instead rejects (AbortError) on exactly that
 * supersession (Browser Runtime 49637057119, 0d36f7fc). Endless animations (a
 * spinner) are not motion that ends. A paused one never settles and fails the
 * poll, as a hang would have. (The check is written out in each evaluate: the
 * page's CSP refuses eval.) */

// In the elements matching `scope` (a selector), or the whole document without one.
async function motionSettled(page, scope = null, {subtree = true} = {}) {
  await expect.poll(() => page.evaluate(([scope, subtree]) => {
    const roots = scope ? [...document.querySelectorAll(scope)] : [document];
    return roots.flatMap(root => (root === document ? document.getAnimations() : root.getAnimations({subtree})))
      .filter(motion => Number.isFinite(motion.effect?.getComputedTiming().endTime))
      .every(motion => motion.playState === 'finished' || motion.playState === 'idle');
  }, [scope, subtree]), `the motion in ${scope || 'the page'} has ended`).toBe(true);
}

// In a locator's element, or in its descendants matching `within`.
async function motionSettledIn(locator, {within = null, subtree = true} = {}) {
  await expect.poll(() => locator.evaluate((node, [within, subtree]) => {
    const roots = within ? [...node.querySelectorAll(within)] : [node];
    return roots.flatMap(root => root.getAnimations({subtree}))
      .filter(motion => Number.isFinite(motion.effect?.getComputedTiming().endTime))
      .every(motion => motion.playState === 'finished' || motion.playState === 'idle');
  }, [within, subtree]), `the motion in ${within || 'the element'} has ended`).toBe(true);
}

module.exports = { motionSettled, motionSettledIn };
