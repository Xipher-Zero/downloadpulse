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
 * while a dialog is open. It stays, unchanged, for as long as the drag is over
 * the window -- however long the pointer rests (an engine says dragover only
 * as it moves, or every 350 ms: no timer can tell a resting drag from a gone
 * one) and whatever element is beneath it (the overlay itself never takes the
 * pointer). It leaves only when the drag does: a dragleave out of the window
 * (its point outside the window, or the last element the drag entered left),
 * drop, dragend, blur or Escape. A drag that ended unseen (cancelled outside
 * the window) is over by the next mouse move: none is said while one lasts.
 *
 * A drop onto the window always says what it did: the summary of what was
 * added (DPTransferFiles), or that nothing was -- it held nothing to add, the
 * account cannot add downloads, or a dialog is open. A drop the page keeps
 * (text onto a field) or one from the page itself is not a drop to add.
 *
 * The desktop application on Linux and macOS captures a drag from another
 * application in its shell instead (desktop-drop-capture.patch): the page
 * hears none of its drag events, but the shell tells it the drag's course
 * (event dp-native-drag, a fixed detail: phase enter, leave or drop, and on
 * entry a coarse kind, files or link). The overlay follows that course as it
 * follows a drag here -- the same states and rules, no timer -- and while it
 * lasts only the shell's leave or drop, or Escape, ends it: a mouse move, a
 * blur or a web drag event the engine says meanwhile does not (1.0.12, V3d).
 * The drop's files reach the page through
 * the shell (desktop/supervisor.py; app.js, event desktop_drop), which says
 * what was added or why nothing was. */
(function () {
  'use strict';

  const overlay = document.getElementById('dp-drop-overlay');
  let depth = 0;
  let inPage = false;              // the drag started in this document
  // A drag the desktop shell captured (dp-native-drag) is under way: from its
  // enter until the shell says it left or dropped, only the shell (or Escape)
  // ends the overlay -- the engine may still say mouse moves, a blur or web
  // drag events of its own meanwhile, and none of them is the drag's end.
  let native = false;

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
  function permitted() {
    return window.downloadPulseAuth?.can('transfers.submit') ? 'accept' : 'denied';
  }
  function stateFor(event) {
    if (inPage || !carriesDrop(event.dataTransfer) || dialogOpen() || nativeInsertion(event)) return 'hidden';
    return permitted();
  }

  function show(state) {
    if (overlay && overlay.dataset.state !== state) overlay.dataset.state = state;
  }
  function reset() {
    depth = 0;
    native = false;
    show('hidden');
  }
  // Every end but the shell's own and Escape: ignored while a native drag lasts.
  function resetUnlessNative() {
    if (!native) reset();
  }
  function follow(event) {
    const state = stateFor(event);
    show(state);
    return state;
  }
  // A dragleave out of the window, not onto another of its elements: its point
  // is outside the window (an engine may say 0,0 then). A leave whose matching
  // enter was lost (the element beneath replaced as the page redraws) is not
  // counted on, so the overlay never stays after the drag has left.
  function leftWindow(event) {
    const x = event.clientX;
    const y = event.clientY;
    return x <= 0 || y <= 0 || x >= window.innerWidth || y >= window.innerHeight;
  }
  function nothingAdded(title, body) {
    window.DPTransferFiles.nothingAdded(title, body);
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
  window.addEventListener('dragend', () => { inPage = false; resetUnlessNative(); }, true);

  window.addEventListener('dragenter', event => {
    depth += 1;
    if (!native) follow(event);
  });

  window.addEventListener('dragleave', event => {
    depth = Math.max(0, depth - 1);
    if (!depth || leftWindow(event)) resetUnlessNative();
  });

  window.addEventListener('dragover', event => {
    const state = native ? overlay?.dataset.state : follow(event);
    if (!nativeInsertion(event) && event.dataTransfer) event.dataTransfer.dropEffect = state === 'accept' ? 'copy' : 'none';
  });

  window.addEventListener('drop', event => {
    const fromPage = inPage;
    const state = stateFor(event);
    inPage = false;
    reset();
    // Not a drop to add: one from the page itself, or text a field takes.
    if (fromPage || nativeInsertion(event)) return;
    if (dialogOpen()) return nothingAdded('drop.nothing_added', 'drop.dialog_open');
    if (state === 'denied') return nothingAdded('drop.overlay.denied_title', 'drop.overlay.denied_hint');
    const dropped = state === 'accept' && event.dataTransfer ? collect(event.dataTransfer) : null;
    if (!dropped || (!dropped.files.length && !dropped.refused.length && !dropped.text)) {
      return nothingAdded('drop.nothing_added', 'drop.overlay.hint');
    }
    window.DPTransferFiles.submitDropped(dropped);
  });

  // The desktop shell's drag (above): only a drag carrying files or links
  // shows the overlay, never while a dialog is open.
  window.addEventListener('dp-native-drag', event => {
    const detail = event.detail || {};
    if (detail.phase === 'enter') {
      const state = detail.kind !== 'files' && detail.kind !== 'link' || dialogOpen() ? 'hidden' : permitted();
      native = state !== 'hidden';
      show(state);
    } else if (detail.phase === 'leave' || detail.phase === 'drop') {
      reset();
    }
  });

  window.addEventListener('blur', resetUnlessNative);
  window.addEventListener('keydown', event => { if (event.key === 'Escape') reset(); });
  // No mouse move is said while a drag lasts: one means it has ended.
  window.addEventListener('mousemove', () => {
    if (!native && overlay && overlay.dataset.state !== 'hidden') reset();
  });
})();
