/* A transfer's files, floating over the list (window.DPFileLists): the one owner
 * of the chevron after a multi-file transfer's name and of the read-only list it
 * opens beside that name, for Downloads and the Dashboard's Download Activity alike.
 *
 * The chevron shows only for more than one ACTUAL file (the server's
 * actual_file_count: never links, mirrors, aliases or associations). The list
 * is a body-level panel in the shared menu material (.dp-dropdown-menu), as the
 * provider picker's: no row is added, moved or resized for it, and nothing
 * behind it scrolls. One is open at a time, known by its table and its
 * transfer's id, never by a row's element: rows drawn anew keep it. It acts on
 * nothing; Details does. A file's badge says what Details' own says
 * (DPDetailCandidates.statusExplained).
 *
 * Its status column is as wide as the longest label a file can have in the
 * page's language (DPDetailCandidates.fileStatuses), and the panel as its
 * columns (ui-transfer-files.css). The files read so far never set a width, so
 * neither scrolling nor a refresh changes one.
 *
 * It closes on Escape, a press or focus elsewhere, its chevron again, another
 * page, its chevron gone or scrolled out of its table, a refused read, and
 * another session. While open, a desktop window hidden in the tray is kept
 * (DPWindowState), as with the picker.
 *
 * Bounds: one page of PAGE files is held and drawn, whatever the transfer's
 * size, and scrolling asks for the page it needs, at most once every
 * SCROLL_MS however fast it goes; one read at a time; while
 * open, live changes re-read that page at most once every REFRESH_MS.
 *
 * Lifecycle: only a list that is shown reads or draws. Closed, its read and
 * timers end; in a hidden window they end too, and it reads again once shown.
 * An answer that was overtaken by any of these draws nothing. */
(function () {
  'use strict';

  const PAGE = 60, EDGE = 12, ROW = 48, VIEW = 324, SCROLL_MS = 150, REFRESH_MS = 2000;
  const T = (key, values) => window.DPI18n.t(key, values);
  const BODIES = ['t-tbody', 'dash-tbody'];
  // The one open list.
  let open = null;

  function toggleMarkup(t) {
    const count = Number(t && t.actual_file_count);
    if (!Number.isInteger(count) || count < 2) return '';
    const label = esc(T('details.files.title_count', {count}));
    return '<button type="button" class="dp-files-toggle" data-dp-stop="click" aria-haspopup="dialog" aria-expanded="false" data-dp-files="' +
      count + '" aria-label="' +
      label + '" data-tooltip="' + label + '">' + window.DPIcons.svg('chevronRight') + '</button>';
  }

  const rowOf = state => document.getElementById(state.body)?.querySelector(':scope > tr[data-torrent-id="' + state.id + '"]');
  const toggleOf = state => rowOf(state)?.querySelector('.dp-files-toggle') || null;
  const listOf = state => state.panel.querySelector('.dp-files-list');
  const shown = state => !state.closed && !document.hidden &&
    Boolean(document.getElementById(state.body)?.closest('.view')?.classList.contains('active'));
  const reader = () => {
    const session = window.downloadPulseAuth?.session?.() || null;
    return session ? [session.account_id, session.role, session.account_generation].join() : '';
  };

  function build(body, id) {
    const state = {body, id, reader: reader(), count: 0, total: 0, offset: 0, files: null, error: '', reading: null, due: 0,
      timer: null, pace: null, scroll: 0, changed: false, closed: false};
    const panel = document.createElement('div');
    panel.className = 'dp-dropdown-menu dp-files-menu';
    panel.id = 'dp-files-menu';
    panel.tabIndex = -1;
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'false');
    panel.setAttribute('aria-labelledby', 'dp-files-title');
    panel.innerHTML = '<div class="dp-files-title" id="dp-files-title"></div>' +
      '<div class="dp-files" role="region" aria-labelledby="dp-files-title" tabindex="0"><p class="dp-files-note" role="status"></p>' +
      // The progress line's own look is the tables' (dp-downloads-styled-tbody).
      '<ul class="dp-files-list dp-downloads-styled-tbody" role="list"></ul></div>';
    state.panel = panel;
    state.region = panel.querySelector('.dp-files');
    state.region.addEventListener('scroll', () => {
      if (!shown(state)) return;
      state.scroll = state.region.scrollTop;
      if (!state.pace) state.pace = setTimeout(() => { state.pace = null; reach(state); }, SCROLL_MS);
    }, {passive: true});
    panel.addEventListener('keydown', event => { if (event.key === 'Tab') leaveByTab(state, event); });
    return state;
  }

  /* The panel follows its transfer's chevron as drawn now; without one, it closes. */
  function attach(state) {
    const toggle = toggleOf(state);
    if (!toggle) { close(state); return false; }
    toggle.setAttribute('aria-expanded', 'true');
    toggle.setAttribute('aria-controls', state.panel.id);
    state.count = Number(toggle.dataset.dpFiles);
    const title = state.panel.firstElementChild, words = toggle.getAttribute('aria-label');
    if (title.textContent !== words) title.textContent = words;
    if (!state.panel.isConnected) {
      document.body.append(state.panel);
      size(state);
    }
    place(state);
    return !state.closed;
  }
  /* The status column's width: every label a file can have, drawn once unseen. */
  function size(state) {
    const labels = document.createElement('div');
    labels.className = 'dp-files-status dp-files-sizer dp-downloads-styled-tbody';   // as in the list
    labels.setAttribute('aria-hidden', 'true');
    labels.innerHTML = window.DPDetailCandidates.fileStatuses.map(status => badge(status, {presentation_status: status})).join('');
    state.panel.append(labels);
    state.panel.style.setProperty('--dp-files-status-width', Math.ceil(labels.getBoundingClientRect().width) + 'px');
    labels.remove();
  }
  /* Under the name, from its start; above it where that side has more room. Its
   * height is its files', at most VIEW and the room there, whatever has been
   * read yet, so an answer moves nothing. A chevron its table (or the window)
   * no longer shows has nothing beside it: the panel closes. */
  function place(state) {
    const toggle = toggleOf(state);
    if (!toggle) return;
    const GAP = 4, MARGIN = 8;
    const at = toggle.getBoundingClientRect(), middle = (at.top + at.bottom) / 2;
    const table = toggle.closest('table'), frame = table.parentElement.getBoundingClientRect();
    const top = Math.max(0, frame.top, table.tHead?.getBoundingClientRect().bottom || 0);
    if (middle < top || middle > Math.min(window.innerHeight, frame.bottom)) { close(state, {focus: true}); return; }
    const name = (toggle.closest('.dp-transfer-name-line') || toggle).getBoundingClientRect();
    const {panel, region} = state;
    const around = panel.offsetHeight - region.offsetHeight, files = Math.min(VIEW, (state.total || state.count) * ROW);
    const below = window.innerHeight - MARGIN - GAP - at.bottom, above = at.top - GAP - MARGIN;
    const up = below < around + files && above > below;
    region.style.height = Math.min(files, Math.max(ROW, (up ? above : below) - around)) + 'px';
    const height = panel.offsetHeight, width = panel.offsetWidth;
    const start = getComputedStyle(panel).direction === 'rtl' ? name.right - width : name.left;
    panel.style.left = Math.round(Math.max(MARGIN, Math.min(start, window.innerWidth - MARGIN - width))) + 'px';
    panel.style.top = Math.round(Math.max(MARGIN, Math.min(up ? at.top - GAP - height : at.bottom + GAP,
      window.innerHeight - MARGIN - height))) + 'px';
  }

  /* Tab goes from the list to its explained badges and, past either end, back
   * to the chevron. Files not drawn yet are not an end: the list moves on. */
  function leaveByTab(state, event) {
    const stops = [state.region, ...state.region.querySelectorAll('[tabindex="0"]')];
    const back = event.shiftKey, index = stops.indexOf(document.activeElement);
    if (index < 0 || (back ? index > 0 : index < stops.length - 1)) return;
    event.preventDefault();
    if (!back && state.files && state.offset + state.files.length < state.total) state.region.scrollTop += VIEW;
    else close(state, {focus: true});
  }

  /* Its read and its timers end; a read already answered finds itself overtaken. */
  function stop(state) {
    state.reading?.abort();
    clearTimeout(state.timer);
    clearTimeout(state.pace);
    state.reading = state.timer = state.pace = null;
  }

  /* A hidden window: everything stops; shown again, it reads what it missed. */
  function settle(state) {
    if (!shown(state)) {
      if (state.reading || state.pace || state.timer) state.changed = true;
      stop(state);
      return;
    }
    reach(state);
    if (state.reading) state.changed = false;
    if (state.changed) changed(state);
  }

  /* focus: back to the chevron, moving nothing, when the panel had it. */
  function close(state, {focus = false} = {}) {
    if (state.closed) return;
    if (open === state) open = null;
    state.closed = true;
    stop(state);
    const toggle = toggleOf(state), inside = state.panel.contains(document.activeElement);
    if (toggle) { toggle.setAttribute('aria-expanded', 'false'); toggle.removeAttribute('aria-controls'); }
    state.panel.remove();
    if (focus && inside) toggle?.focus({preventScroll: true});
  }

  function toggle(body, id) {
    const current = open;
    if (current) close(current, {focus: true});
    if (current?.body === body && current.id === id) return;
    const state = open = build(body, id);
    if (!attach(state)) return;
    draw(state);
    state.region.focus({preventScroll: true});
    read(state, 0);
  }

  /* An owner drew its rows again: the open list goes on beside its transfer's
   * new chevron, or closes, its transfer no longer shown with files. Rows that
   * stand for a page still on its way say nothing yet. */
  function redrawn() {
    // Rows put back from their markup may say a list is open: only the open one's chevron does.
    for (const id of BODIES) {
      for (const chevron of document.getElementById(id)?.querySelectorAll('.dp-files-toggle[aria-expanded="true"]') || []) {
        if (open && chevron === toggleOf(open)) continue;
        chevron.setAttribute('aria-expanded', 'false');
        chevron.removeAttribute('aria-controls');
      }
    }
    if (open && !('dpPlaceholder' in (document.getElementById(open.body)?.dataset || {}))) attach(open);
  }

  function fileMarkup(file) {
    const name = esc(file.filename || T('transfer.unnamed'));
    return '<span class="dp-files-name" dir="auto" data-tooltip-overflow="1" data-tooltip="' + name + '">' + name + '</span>' +
      '<span class="dp-files-progress">' + progress(file.progress, file.presentation_status,
        file.active_execution_progress, file.active_execution_basis, null) + '</span>' +
      '<span class="dp-files-status">' + badge(file.presentation_status, file, window.DPDetailCandidates.statusExplained(file)) + '</span>';
  }

  function draw(state) {
    const list = listOf(state), note = state.panel.querySelector('.dp-files-note');
    const words = state.error ? T('details.load_failed', {reason: state.error}) : state.files ? '' : T('common.loading');
    if (note.textContent !== words) note.textContent = words;
    note.hidden = !words;
    const files = state.files || [];
    list.style.paddingBlock = state.offset * ROW + 'px ' + Math.max(0, state.total - state.offset - files.length) * ROW + 'px';
    // A file still drawn keeps its element, and a badge its focus; only what changed is written.
    const focused = list.contains(document.activeElement) ? document.activeElement : null, holder = focused?.closest('li');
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
    if (focused && document.activeElement !== focused) {
      (focused.isConnected ? focused : holder.isConnected && holder.querySelector('[tabindex="0"]') || state.region)
        .focus({preventScroll: true});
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
    if (failure ? [401, 403, 404].includes(failure.status) : !page || page.total < 2) { close(state, {focus: true}); return; }
    if (failure) {
      state.error = sanitizeErrorMsg(failure.message);
      draw(state);
    } else {
      Object.assign(state, {total: page.total, offset: page.offset, files: page.files, error: ''});
      if (!page.files.length && offset > 0) { read(state, Math.max(0, page.total - PAGE)); return; }
      draw(state);
      place(state);
      if (state.closed) return;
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
  const withOpen = act => () => { if (open) act(open); };
  const within = (state, node) => node instanceof Node && (state.panel.contains(node) || Boolean(toggleOf(state)?.contains(node)));

  // The chevron's own click, in either table; its row's action stops at it (data-dp-stop).
  document.addEventListener('click', event => {
    const row = event.target instanceof Element && event.target.closest('.dp-files-toggle')?.closest('tr[data-torrent-id]');
    if (row) toggle(row.parentElement.id, Number(row.dataset.torrentId));
  }, true);
  // A press or focus anywhere else ends it, and stays where it went.
  for (const elsewhere of ['pointerdown', 'focusin']) {
    document.addEventListener(elsewhere, event => { if (open && !within(open, event.target)) close(open); }, true);
  }
  // The Escape that dismissed an explanation within the list is the explanation's;
  // one that dismissed the chevron's own tooltip still closes the list.
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !open) return;
    const explained = open.panel.matches(':hover') || listOf(open).contains(document.activeElement);
    if (explained && window.DPTooltip?.dismissedBy(event)) return;
    event.preventDefault();
    close(open, {focus: true});
  });
  // The page or the table scrolled (never the list itself), or the window's size changed.
  window.addEventListener('scroll', event => { if (open && !open.panel.contains(event.target)) place(open); },
    {passive: true, capture: true});
  const resized = withOpen(state => { size(state); place(state); });
  window.addEventListener('resize', resized, {passive: true});
  // A language's own letters may come with their font only once they are drawn.
  document.fonts?.addEventListener('loadingdone', resized);

  document.addEventListener('downloadpulse:execution-activity-changed', withOpen(changed));
  document.addEventListener('downloadpulse:transfer-updated', event => {
    if (open && open.id === Number(event.detail?.transferId)) changed(open);
  });
  document.addEventListener('visibilitychange', withOpen(settle));
  document.addEventListener('downloadpulse:navigation', withOpen(state => close(state)));
  for (const drawn of ['downloadpulse:downloads-rendered', 'downloadpulse:dashboard-recent-rendered']) {
    document.addEventListener(drawn, redrawn);
  }
  // The same files in the new words, once the rows are drawn in them; nothing is read.
  document.addEventListener('downloadpulse:locale-changed', () => queueMicrotask(() => {
    if (open) size(open);
    redrawn();
    if (open) draw(open);
  }));
  // Another reader, or none: what the last one was shown goes.
  document.addEventListener('downloadpulse:session-changed', withOpen(state => {
    const now = reader();
    if (state.reader && now !== state.reader) close(state);
    else state.reader = now;
  }));
  window.DPWindowState?.register('file-list', {releasable: () => !open});

  window.DPFileLists = Object.freeze({toggleMarkup});
})();
