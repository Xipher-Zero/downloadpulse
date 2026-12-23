/* A transfer's files, in place (window.DPTransferFiles): the one owner of the
 * chevron after a multi-file transfer's name and of the read-only list it opens
 * beneath the row, for Downloads and the Dashboard's Download Activity alike.
 *
 * The chevron shows only for more than one ACTUAL file (the server's
 * actual_file_count: never links, mirrors, aliases or associations). The list
 * is a table row of its own without data-torrent-id, so nothing that counts,
 * measures, orders, selects or drags transfers ever sees it. One is open in
 * each table, known by its transfer's id. It acts on nothing; Details does.
 *
 * Bounds: one page of PAGE files is held and drawn, whatever the transfer's
 * size, and scrolling asks for the page it needs, at most once every
 * SCROLL_MS however fast it goes; one read at a time; while
 * open, live changes re-read that page at most once every REFRESH_MS.
 *
 * Lifecycle: only a list that is shown reads or draws. Closed, its read and
 * timers end. Left -- another page, a hidden window, its rows replaced -- they
 * end too, and it reads again once shown. A list whose transfer is gone, or
 * that this reader may no longer read, closes. An answer that was overtaken by
 * any of these draws nothing. */
(function () {
  'use strict';

  const PAGE = 60, EDGE = 12, ROW = 48, SCROLL_MS = 150, REFRESH_MS = 2000;
  const T = (key, values) => window.DPI18n.t(key, values);
  // The one open list of each table body, by its id.
  const open = new Map();

  function toggleMarkup(t) {
    const count = Number(t && t.actual_file_count);
    if (!Number.isInteger(count) || count < 2) return '';
    const label = esc(T('details.files.title_count', {count}));
    return '<button type="button" class="dp-files-toggle" data-dp-stop="click" aria-expanded="false" aria-label="' +
      label + '" data-tooltip="' + label + '">' + window.DPIcons.svg('chevronRight') + '</button>';
  }

  const rowOf = state => state.body.querySelector(':scope > tr[data-torrent-id="' + state.id + '"]');
  const toggleOf = state => rowOf(state)?.querySelector('.dp-files-toggle') || null;
  const listOf = state => state.panel.querySelector('.dp-files-list');
  const shown = state => !state.closed && state.panel.isConnected && !document.hidden &&
    Boolean(state.body.closest('.view')?.classList.contains('active'));
  const reader = () => {
    const session = window.downloadPulseAuth?.session?.() || null;
    return session ? [session.account_id, session.role, session.account_generation].join() : '';
  };

  function build(body, id) {
    const state = {body, id, reader: reader(), total: 0, offset: 0, files: null, error: '', reading: null, due: 0,
      timer: null, pace: null, scroll: 0, changed: false, left: false, closed: false};
    const panel = document.createElement('tr');
    panel.className = 'dp-files-row';
    panel.innerHTML = '<td><div class="dp-files" role="region" tabindex="0"><p class="dp-files-note" role="status"></p>' +
      '<ul class="dp-files-list" role="list"></ul></div></td>';
    state.panel = panel;
    state.region = panel.querySelector('.dp-files');
    state.region.id = 'dp-files-' + body.id;
    state.region.addEventListener('scroll', () => {
      if (!shown(state)) return;
      state.scroll = state.region.scrollTop;
      if (!state.pace) state.pace = setTimeout(() => { state.pace = null; reach(state); }, SCROLL_MS);
    }, {passive: true});
    return state;
  }

  /* The list stands beneath its transfer's row, across the columns shown. */
  function attach(state) {
    const row = rowOf(state), toggle = toggleOf(state);
    if (!row || !toggle) { close(state); return false; }
    if (row.nextElementSibling !== state.panel) row.after(state.panel);
    fit(state);
    toggle.setAttribute('aria-expanded', 'true');
    toggle.setAttribute('aria-controls', state.region.id);
    state.region.setAttribute('aria-label', toggle.getAttribute('aria-label'));
    return true;
  }
  /* Across the columns shown, and no taller than its table shows at once
   * beneath the heading and the row (from 780px the table scrolls within its
   * card; narrower, the page does, and the style sheet's bound is enough). */
  function fit(state) {
    const head = state.body.closest('table').tHead, cells = [...head.querySelectorAll('th')];
    state.panel.firstElementChild.colSpan = Math.max(1, cells.filter(cell => cell.getClientRects().length).length);
    const room = window.matchMedia('(min-width: 780px)').matches
      ? state.body.closest('table').parentElement.clientHeight - head.offsetHeight - (rowOf(state)?.offsetHeight || 0) - 14 : 0;
    if (room > 0) state.region.style.setProperty('--dp-files-room', Math.max(120, room) + 'px');
    else state.region.style.removeProperty('--dp-files-room');
  }

  /* Its read and its timers end; a read already answered finds itself overtaken. */
  function stop(state) {
    state.reading?.abort();
    clearTimeout(state.timer);
    clearTimeout(state.pace);
    state.reading = state.timer = state.pace = null;
  }

  /* Left or back: not shown, everything stops; shown again, it stands where it
   * was scrolled to and reads what it missed. */
  function settle(state) {
    if (!shown(state)) {
      if (state.reading || state.pace || state.timer) state.changed = true;
      stop(state);
      state.left = true;
      return;
    }
    if (state.left) {
      state.left = false;
      fit(state);
      state.region.scrollTop = state.scroll;
      reach(state);
      if (state.reading) state.changed = false;
    }
    if (state.changed) changed(state);
  }

  function close(state) {
    if (open.get(state.body.id) === state) open.delete(state.body.id);
    state.closed = true;
    stop(state);
    const toggle = toggleOf(state);
    if (toggle) { toggle.setAttribute('aria-expanded', 'false'); toggle.removeAttribute('aria-controls'); }
    state.panel.remove();
  }

  function toggle(body, id) {
    const current = open.get(body.id);
    if (current) close(current);
    if (current?.id === id) return;
    const state = build(body, id);
    open.set(body.id, state);
    if (!attach(state)) return;
    draw(state);
    read(state, 0);
  }

  /* An owner about to draw its rows again: the returned call puts the open list
   * back under its row, where it was scrolled to and with the focus it or its
   * chevron had -- or closes it, its transfer no longer shown with files. */
  function hold(body) {
    const state = open.get(body?.id);
    const active = document.activeElement;
    const inside = state?.panel.contains(active), onChevron = state && active !== null && active === toggleOf(state);
    if (state && shown(state)) state.scroll = state.region.scrollTop;
    return () => {
      // Rows an owner put back from their markup may carry a copy of a list: never the list.
      for (const copy of body?.querySelectorAll(':scope > .dp-files-row') || []) if (copy !== state?.panel) copy.remove();
      for (const chevron of body?.querySelectorAll('.dp-files-toggle[aria-expanded="true"]') || []) {
        chevron.setAttribute('aria-expanded', 'false');
        chevron.removeAttribute('aria-controls');
      }
      if (!state || state.closed || !attach(state)) return;
      state.region.scrollTop = state.scroll;
      settle(state);
      if (inside) state.region.focus({preventScroll: true});
      else if (onChevron) toggleOf(state).focus({preventScroll: true});
    };
  }

  function fileMarkup(file) {
    const name = esc(file.filename || T('transfer.unnamed'));
    return '<span class="dp-files-name" dir="auto" data-tooltip-overflow="1" data-tooltip="' + name + '">' + name + '</span>' +
      '<span class="dp-files-progress">' + progress(file.progress, file.presentation_status,
        file.active_execution_progress, file.active_execution_basis, null) + '</span>' +
      '<span class="dp-files-status">' + badge(file.presentation_status, file) + '</span>';
  }

  function draw(state) {
    const list = listOf(state), note = state.panel.querySelector('.dp-files-note');
    const words = state.error ? T('details.load_failed', {reason: state.error}) : state.files ? '' : T('common.loading');
    if (note.textContent !== words) note.textContent = words;
    note.hidden = !words;
    const files = state.files || [];
    list.style.paddingBlock = state.offset * ROW + 'px ' + Math.max(0, state.total - state.offset - files.length) * ROW + 'px';
    // A file still drawn keeps its element; only what changed is written.
    const kept = new Map([...list.children].map(item => [item.dataset.dpFile, item]));
    const items = files.map((file, index) => {
      const key = String(file.id), item = kept.get(key) || document.createElement('li');
      const markup = fileMarkup(file);
      if (item.dpMarkup !== markup) { item.innerHTML = markup; item.dpMarkup = markup; }
      item.dataset.dpFile = key;
      item.setAttribute('aria-setsize', String(state.total));
      item.setAttribute('aria-posinset', String(state.offset + index + 1));
      return item;
    });
    if (items.length !== list.children.length || items.some((item, index) => list.children[index] !== item)) {
      list.replaceChildren(...items);
    }
  }

  /* The page the scroll position needs, when the one held does not cover it. */
  function reach(state) {
    if (!shown(state) || !state.files || state.reading) return;
    const first = Math.floor(state.scroll / ROW), last = first + Math.ceil(state.region.clientHeight / ROW);
    const above = first - EDGE < state.offset && state.offset > 0;
    const below = last + EDGE > state.offset + state.files.length && state.offset + state.files.length < state.total;
    if (above || below) read(state, Math.max(0, Math.min(first - Math.floor((PAGE - (last - first)) / 2), state.total - PAGE)));
  }

  /* One page, for this list while it is shown: an answer (or a failure) that
   * something overtook draws nothing. A transfer that is gone, that has no
   * list left, or that this reader may not read closes it. */
  async function read(state, offset) {
    if (state.reading) return;
    if (!shown(state)) { state.changed = true; return; }
    clearTimeout(state.timer);
    state.timer = null;
    const request = state.reading = new AbortController();
    const settled = () => {
      if (state.reading !== request) return false;
      state.reading = null;
      state.due = Date.now() + REFRESH_MS;
      if (shown(state)) return true;
      state.changed = true;
      return false;
    };
    let page = null, failure = null;
    try {
      page = await api('GET', '/torrents/' + state.id + '/files?offset=' + offset + '&limit=' + PAGE, null, 0,
        {signal: request.signal});
    } catch (error) { failure = error; }
    if (!settled()) return;
    if (failure ? [401, 403, 404].includes(failure.status) : !page || page.total < 2) { close(state); return; }
    if (failure) {
      state.error = sanitizeErrorMsg(failure.message);
      draw(state);
    } else {
      const opening = !state.files;
      Object.assign(state, {total: page.total, offset: page.offset, files: page.files, error: ''});
      if (!page.files.length && offset > 0) { read(state, Math.max(0, page.total - PAGE)); return; }
      draw(state);
      if (opening) state.region.scrollIntoView({block: 'nearest'});
      reach(state);
    }
    if (state.changed) changed(state);
  }

  /* Something changed: this page is read again, no sooner than REFRESH_MS after
   * the last read, however many changes there were. */
  function changed(state) {
    if (!shown(state) || state.reading) { state.changed = true; return; }
    state.changed = false;
    if (state.timer) return;
    state.timer = setTimeout(() => {
      state.timer = null;
      read(state, state.offset);
    }, Math.max(0, state.due - Date.now()));
  }
  const everyOpen = act => [...open.values()].forEach(act);

  // The chevron's own click, in either table; its row's action stops at it (data-dp-stop).
  document.addEventListener('click', event => {
    const row = event.target instanceof Element && event.target.closest('.dp-files-toggle')?.closest('tr[data-torrent-id]');
    if (row) toggle(row.parentElement, Number(row.dataset.torrentId));
  }, true);
  document.addEventListener('downloadpulse:execution-activity-changed', () => everyOpen(changed));
  document.addEventListener('downloadpulse:transfer-updated', event =>
    everyOpen(state => { if (state.id === Number(event.detail?.transferId)) changed(state); }));
  // Left, back, or its rows drawn anew (also as an empty or failed list).
  for (const moment of ['downloadpulse:navigation', 'visibilitychange', 'downloadpulse:downloads-rendered',
    'downloadpulse:dashboard-recent-rendered']) document.addEventListener(moment, () => everyOpen(settle));
  // The same files in the new words; nothing is read.
  document.addEventListener('downloadpulse:locale-changed', () => everyOpen(draw));
  // Another reader, or none: what the last one was shown goes.
  document.addEventListener('downloadpulse:session-changed', () => everyOpen(state => {
    const now = reader();
    if (state.reader && now !== state.reader) close(state);
    else state.reader = now;
  }));
  window.addEventListener('resize', () => everyOpen(fit), {passive: true});

  window.DPTransferFiles = Object.freeze({toggleMarkup, hold});
})();
