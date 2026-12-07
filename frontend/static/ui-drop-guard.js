/* DownloadPulse window drop guard: the one owner of a drop's default.
 *
 * A file or link dropped on a page is opened by the browser in place of that
 * page; in a desktop WebView that replaces the application with a file://
 * address. Every page a window can show cancels it: the application (with
 * ui-drop-submit.js, which handles the drop), the parked desktop window
 * (desktop-parked.html) and the sign-in page (inlined into its script by
 * api/auth_routes.py). Text or links dragged onto an editable field keep the
 * field's own insertion; files never do. DPDropGuard.nativeInsertion is that
 * one rule, for ui-drop-submit.js. */
(() => {
  'use strict';

  function editable(target) {
    const node = target instanceof Element ? target : target && target.parentElement;
    if (!node) return false;
    if (node.isContentEditable) return true;
    const field = node.closest('textarea, input');
    if (!field || field.disabled || field.readOnly) return false;
    return field.tagName === 'TEXTAREA' ||
      ['text', 'search', 'url', 'email', 'tel', 'password', 'number', ''].includes(field.type);
  }

  // A drop the field beneath keeps: text or links (never files) onto an editable field.
  function nativeInsertion(event) {
    const types = event.dataTransfer ? Array.from(event.dataTransfer.types || []) : [];
    return !types.includes('Files') && editable(event.target);
  }

  function guard(event) {
    if (!nativeInsertion(event)) event.preventDefault();
  }

  window.addEventListener('dragenter', guard);
  window.addEventListener('dragover', guard);
  window.addEventListener('drop', guard);
  window.DPDropGuard = Object.freeze({nativeInsertion});
})();
