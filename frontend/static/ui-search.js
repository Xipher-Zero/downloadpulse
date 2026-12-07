/* DPSearch -- THE search lifecycle of the Downloads and Activity Log lists.
 *
 * One controller per list owns that list's search box and its request
 * identity: what the operator is typing, the query committed after a 250 ms
 * pause (or Enter), which request is the newest, the query the shown results
 * answer, and whether that answer covered every eligible record. It never
 * interprets the text -- the server's one search language does
 * (core/search_contract.py) and reports back what it searched and how complete
 * the answer is -- and it never focuses the input, nor replaces or refills it
 * while the person types: only Reset Filters empties it (clear), and a
 * released desktop window coming back puts back the search it had (restore,
 * DPWindowState), so typing is never interrupted.
 *
 * Every request a list makes, search-driven or not (a page, a filter, a
 * refresh), takes a ticket here; only the newest ticket's answer may be
 * shown, so a slow or out-of-order response never lands under newer text,
 * filters or pages. A superseded request is also cancelled (its ticket's
 * signal aborts), so a slow answer never holds back the newer one. A query the server rejects as invalid is not kept:
 * the controller returns to the last query the server accepted and asks the
 * list to show it again, so the results always say what they are for. The
 * list keeps its own filters, order, pages, cursors, selection and rendering.
 *
 * Nothing it does changes the page's geometry: its state is the input's own
 * data-dp-search-state and aria-invalid, and what the operator must be told
 * -- a rejected query, an answer limited to a transfer ID -- is one toast per
 * query, never a line of its own. A query the server refuses as too short
 * (its message_code, search.too_short: the server alone knows the minimum) is
 * told only once the typing has rested: TOO_SHORT_MS after the last edit,
 * unless the text changes, is cleared or restored, or the page navigates
 * first. States: idle (no search), editing (typed, not yet committed),
 * searching, complete, incomplete (the index is still catching up), invalid,
 * unavailable and error.
 */
(function () {
  'use strict';

  const DEBOUNCE_MS = 250;
  // A too-short refusal waits this long after the last edit (BEH-02).
  const TOO_SHORT_MS = 2000;

  function tell(message, kind) {
    try { window.toast(message, kind); } catch (_) {}
  }

  function attach({input, noun, onCommit}) {
    let committed = input.value;
    let accepted = '';
    let latest = 0;
    // The newest request's cancellation; aborted once it is superseded.
    let inflight = null;
    let timer = null;
    // The state of the shown results, restored when an edit is undone.
    let settled = 'idle';
    // A rejected query keeps its state until the operator types again.
    let rejected = false;
    // How complete the shown answer is, as the server reported it:
    // 'complete', 'index_incomplete' or 'unavailable'.
    let completeness = 'complete';
    // When the text was last edited, the refused text already told (or held
    // to be told), and the held too-short toast's timer.
    let editedAt = 0;
    let told = null;
    let held = null;
    function release() {
      if (held) { clearTimeout(held); held = null; }
      told = null;
    }

    function show(state) {
      input.dataset.dpSearchState = state;
      input.setAttribute('aria-invalid', state === 'invalid' ? 'true' : 'false');
    }
    const editing = () => input.dataset.dpSearchState === 'editing';
    // Every request in flight is superseded: none may be shown, so none is
    // left to finish.
    function supersede() {
      latest++;
      if (inflight) { inflight.abort(); inflight = null; }
    }
    function commit() {
      if (timer) { clearTimeout(timer); timer = null; }
      if (input.value === committed) {
        if (editing()) show(settled);
        return;
      }
      committed = input.value;
      supersede();
      show(committed.trim() ? 'searching' : 'idle');
      onCommit();
    }

    show('idle');
    input.addEventListener('input', () => {
      if (timer) clearTimeout(timer);
      editedAt = Date.now();
      release();
      rejected = false;
      show('editing');
      timer = setTimeout(commit, DEBOUNCE_MS);
    });
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter') { event.preventDefault(); commit(); }
    });
    // Leaving the page drops a refusal not yet told.
    document.addEventListener('downloadpulse:navigation', () => { if (held) release(); });

    return Object.freeze({
      // The query the shown results answer ('' for none).
      accepted: () => accepted,
      // The shown answer's completeness; "no matches" is definitive only
      // when it is 'complete'.
      completeness: () => completeness,
      // A new request identity, carrying the query it sends -- the committed
      // text, never the typing -- and the signal that cancels it once it is
      // superseded; every older request is superseded.
      request() {
        supersede();
        inflight = new AbortController();
        const ticket = {id: latest, query: committed.trim(), signal: inflight.signal};
        if (ticket.query && !editing() && !rejected) show('searching');
        return ticket;
      },
      current: ticket => Boolean(ticket) && ticket.id === latest,
      // Supersede every request in flight without starting one.
      invalidate() { supersede(); },
      // The newest answer arrived: true when the list should show it.
      settle(ticket, search) {
        if (ticket.id !== latest) return false;
        const fresh = ticket.query !== accepted;
        accepted = ticket.query;
        const meta = search || {};
        completeness = meta.status === 'index_incomplete' || meta.status === 'unavailable' ? meta.status : 'complete';
        if (rejected) settled = 'invalid';
        else if (meta.status === 'index_incomplete') settled = 'incomplete';
        else if (meta.status === 'unavailable') settled = 'unavailable';
        else settled = meta.mode && meta.mode !== 'none' ? 'complete' : 'idle';
        if (fresh && !rejected) {
          if (meta.status === 'unavailable') tell(window.DPI18n.t('search.unavailable'), 'warn');
          else if (meta.notice) tell(meta.notice, 'info');
        }
        if (!editing()) show(settled);
        return true;
      },
      // The newest request failed: false when it was not the newest. An
      // invalid query is dropped for the last accepted one, which the list is
      // asked to show again ('retried'); the list reports any other failure.
      fail(ticket, error) {
        if (ticket.id !== latest) return false;
        if (error?.status === 400 && error?.detail?.code === 'invalid_query') {
          // The refusal's own words in the shown language where the server names them (``api``).
          const message = String((error.localized && error.message) || error.detail.message || error.message
            || window.DPI18n.t('search.invalid'));
          // A refusal that arrives while the text is being edited is of a
          // text already left: it is neither told nor kept as the box's state
          // (the edit's own commit is asked next, and answers for itself).
          if (!editing()) {
            // ``noun`` names the list ('downloads', 'events'): a whole sentence per list, never the noun spliced in.
            const words = window.DPI18n.t('search.invalid_kept', {message, kept: accepted
              ? window.DPI18n.t('search.still_for', {query: accepted})
              : window.DPI18n.t(noun === 'events' ? 'search.showing_all_events' : 'search.showing_all_downloads')});
            // Once per refused text until it is edited; too short waits for the typing to rest.
            if (ticket.query !== told) {
              told = ticket.query;
              const wait = error.detail.message_code === 'search.too_short' ? editedAt + TOO_SHORT_MS - Date.now() : 0;
              if (wait > 0) held = setTimeout(() => { held = null; tell(words, 'warn'); }, wait);
              else tell(words, 'warn');
            }
            rejected = true;
          }
          committed = accepted;
          supersede();
          if (!editing()) show('invalid');
          onCommit();
          return 'retried';
        }
        if (!editing()) show(error?.status === 503 ? 'unavailable' : 'error');
        return true;
      },
      // The search a released desktop window had, as the committed query the
      // list's next request sends (DPWindowState); nothing is sent here.
      restore(text) {
        if (timer) { clearTimeout(timer); timer = null; }
        release();
        input.value = String(text || '');
        committed = input.value;
        rejected = false;
        supersede();
        show(committed.trim() ? 'searching' : 'idle');
      },
      // Clear the search with the list's other filters (Reset Filters).
      clear() {
        if (timer) { clearTimeout(timer); timer = null; }
        release();
        input.value = '';
        committed = '';
        rejected = false;
        supersede();
        show('idle');
      },
    });
  }

  window.DPSearch = Object.freeze({attach});
})();
