/* DownloadPulse whole-window drop (DND-01).
 *
 * The one owner of dragging files or links onto the window: it keeps the
 * window from navigating to a dropped item, shows the drop overlay
 * (#dp-drop-overlay in index.html, its looks in ui-drop-overlay.css) and hands
 * a drop to the transfer-file owner in app.js (DPTransferFiles.submitDropped,
 * which submits through the same uploadTransferFile as the picker). It
 * decides nothing about what a file is, and the server enforces every
 * permission regardless of what this shows.
 *
 * Window safety is ui-drop-guard.js's, loaded before it: every dragover and
 * drop has its default cancelled (a desktop WebView would otherwise open a
 * dropped file's file:// address in place of the application), except text
 * or links dragged onto an editable field (DPDropGuard.nativeInsertion).
 *
 * The overlay shows only for a drag from outside the page carrying files or
 * links (dataTransfer.types), never for a drag that started in the page (the
 * Downloads queue moves rows with pointer events, never a drag), and never
 * while a dialog is open. It follows the drag by an enter/leave count, hides
 * 150 ms after the last dragover (the page hears no Escape while the system
 * drags, and a drag cancelled outside the window may leave no dragleave), and
 * resets on drop, dragend, blur and Escape. */
(function () {
  'use strict';

  const HIDE_AFTER_MS = 150;
  const overlay = document.getElementById('dp-drop-overlay');
  let depth = 0;
  let hideTimer = 0;
  let inPage = false;              // the drag started in this document

  function types(transfer) {
    return transfer ? Array.from(transfer.types || []) : [];
  }
  function carriesDrop(transfer) {
    const kinds = types(transfer);
    return kinds.includes('Files') || kinds.includes('text/uri-list');
  }
  const nativeInsertion = event => window.DPDropGuard.nativeInsertion(event);
  function dialogOpen() {
    return Boolean(window.DPModal?.mode) || Boolean(window.DPSettingsModal?.showing());
  }
  function stateFor(event) {
    if (inPage || !carriesDrop(event.dataTransfer) || dialogOpen() || nativeInsertion(event)) return 'hidden';
    return window.downloadPulseAuth?.can('transfers.submit') ? 'accept' : 'denied';
  }

  function show(state) {
    if (overlay && overlay.dataset.state !== state) overlay.dataset.state = state;
  }
  function reset() {
    depth = 0;
    window.clearTimeout(hideTimer);
    hideTimer = 0;
    show('hidden');
  }
  function follow(event) {
    const state = stateFor(event);
    show(state);
    window.clearTimeout(hideTimer);
    hideTimer = state === 'hidden' ? 0 : window.setTimeout(reset, HIDE_AFTER_MS);
    return state;
  }

  // What a drop carries, read while its event lasts: files, the names of
  // dropped folders (refused), and otherwise its links or text.
  function collect(transfer) {
    const files = [];
    const refused = [];
    const items = Array.from(transfer.items || []).filter(item => item.kind === 'file');
    if (items.length) {
      items.forEach(item => {
        const entry = typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null;
        const file = item.getAsFile();
        if (entry && entry.isDirectory) refused.push(entry.name || file?.name || '');
        else if (file) files.push(file);
      });
    } else {
      files.push(...Array.from(transfer.files || []));
    }
    let text = '';
    if (!files.length && !refused.length) {
      const uriList = transfer.getData('text/uri-list');
      // RFC 2483: one address per line, '#' lines are comments. A local
      // file's address is never a download source.
      text = (uriList
        ? uriList.split(/\r?\n/).filter(line => line.trim() && !line.trim().startsWith('#'))
        : transfer.getData('text/plain').split(/\r?\n/))
        .map(line => line.trim()).filter(line => line && !/^file:/i.test(line)).join('\n');
    }
    return {files, refused, text};
  }

  window.addEventListener('dragstart', () => { inPage = true; }, true);
  window.addEventListener('dragend', () => { inPage = false; reset(); }, true);

  window.addEventListener('dragenter', event => {
    depth += 1;
    follow(event);
  });

  window.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1);
    if (!depth) reset();
  });

  window.addEventListener('dragover', event => {
    const state = follow(event);
    if (!nativeInsertion(event) && event.dataTransfer) event.dataTransfer.dropEffect = state === 'accept' ? 'copy' : 'none';
  });

  window.addEventListener('drop', event => {
    const accepted = stateFor(event) === 'accept';
    inPage = false;
    reset();
    if (!accepted || !event.dataTransfer) return;
    const dropped = collect(event.dataTransfer);
    if (!dropped.files.length && !dropped.refused.length && !dropped.text) return;
    window.DPTransferFiles.submitDropped(dropped);
  });

  window.addEventListener('blur', reset);
  window.addEventListener('keydown', event => { if (event.key === 'Escape') reset(); });
})();
