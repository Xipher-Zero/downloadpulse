"""The installed desktop application's private control channel.

The native desktop supervisor (``desktop/supervisor.py``) starts this backend
as its own child and hands it the read end of one anonymous pipe and the write
end of another, inherited by the child alone: ``DOWNLOADPULSE_DESKTOP_CONTROL``
names them (descriptors on POSIX, handles on Windows; the numbers are no
secret -- only a process that holds the other ends can speak). There is no
socket, port, URL or file: nothing a page, another account or another process
can connect to. The authority is the supervisor's ownership of this process
and of those pipe ends, never a DownloadPulse account -- HTTP authentication,
roles and permissions are untouched, and nothing here signs a session in or
unlocks the interface. The one thing it may do to a session is end the
desktop window's own (``lock``, below): never a browser's, a server's or one
through Local Port, and never any other credential.

The tray asks four things, each answered by its existing owner:

* ``status`` -- the ``/api/stats`` counters (``api.routes.get_stats``, bound
  by the edge: ``bind_edge``), projected to five numbers;
* ``events`` -- the activity journal (``db.event_journal.page``) after a
  cursor, transfer lifecycle events only (a resume: the outcome
  ``resumed``), projected to identifiers, type, outcome and the transfer's
  name (no message, detail or error text);
* ``pause`` / ``resume`` -- ``ApplicationService.pause_all`` / ``resume_all``;
* ``saves`` -- the files waiting for the person to say where they go (a
  desktop save: ``request_destination``), each handed out once, by an opaque
  number and the name the file is offered under;
* ``saved`` -- where one of them goes: the path the person's own Save dialog
  chose, or none (cancelled), or ``failed`` (the dialog itself failed:
  the save is refused as failed, never reported as cancelled);
* ``show`` -- whether the window was asked to come forward since the
  supervisor last asked (``request_show``: a connected browser's Open
  DownloadPulse), ``quit``: whether the person confirmed Quit in the
  window since then (``request_quit``), and ``reveal``: the completed
  download the window's page asked to see in the file manager
  (``request_reveal``: Show in folder) -- its path and whether it is a
  folder, as the backend itself resolved it -- or none; each answered once;
* ``quit_prompt`` -- the window was closed where no tray can open it again
  (Linux): ask the window's own page -- never a browser tab or a Local Port
  client (``api.routes._sse_prompt_window``, bound by the edge: ``bind_edge``)
  -- whether to quit, with a fresh
  single-use nonce the answer must carry; ``prompted`` says whether such a page
  was there to ask (if not, the supervisor minimizes the window);
* ``release_prompt`` -- the window has been hidden in the tray long enough to
  be released (its shell ended to free its memory, Linux): ask the window's
  own page, as ``quit_prompt`` does, whether it can be -- with a fresh
  single-use nonce. The page answers (PUT /desktop/window-state,
  ``answer_release``) whether nothing would be lost, with the state it would
  come back to; ``show`` hands the supervisor that answer once (``release``:
  the nonce and whether it is releasable, never the state);
* ``released`` -- the supervisor released the window on that answer: its
  state is kept here, in this process only, with the activity journal's
  position at that moment, for the relaunched page to take once
  (GET /desktop/window-state, ``take_restore``). Nothing is written anywhere.
* ``park`` -- where the window's process must stay (Windows and macOS: their
  tray is the shell's own), the window released on that answer keeps its shell
  and lets its page go instead: the window's own page alone is told
  (``desktop_park``) to leave for the parked page, which waits here
  (GET /desktop/parked, ``wait_unparked``) until Open; ``parked`` says whether
  any such page was told. None told: the kept state is dropped (no page will
  take it) and the window stays as it was;
* ``unpark`` -- Open on a parked window: the parked page is answered and goes
  back to the application, which takes the kept state as a relaunched page
  does; ``parked`` says whether the parked page had arrived. If it never did,
  the application's page never left and the kept state is dropped.
* ``lock`` -- the window was closed to the tray (1.0.12 MAC-04): every
  session signed in through the window's own address ends
  (``SessionStore.revoke_window``, tagged at sign-in:
  ``api.auth_routes.window_session``), and with it its live event streams, so
  the window's page goes to the sign-in page by itself; ``ended`` says how
  many. Nothing else changes: no browser, server or Local Port session, no
  API or browser-extension token, no transfer. With no password (open mode)
  there is none to end;
* ``blank`` -- the window is being closed to the tray with its sign-in about
  to end (1.0.12 V2): the window's own page alone -- a page at the window's
  address signed in with a window session, which the ``lock`` that follows
  ends (``api.routes._sse_blank_window``, bound by the edge: ``bind_edge``) --
  is told to cover itself with a blank in its theme's background, with a fresh
  single-use nonce; ``told`` says whether such a page was there. The page
  acknowledges once the blank is drawn (POST /desktop/blanked,
  ``acknowledge_blank``), which triggers nothing; the blank stays until the
  page is replaced (the sign-in page);
* ``blanked`` -- whether that page has acknowledged the blank: the supervisor
  hides the window once it has, then locks it while hidden;
* ``locked`` -- whether the window's page has yet to reach the sign-in page
  since a ``lock`` ended its sign-in (``window_signed_out``: the sign-in page
  asked at the window's own address with the cookie of a session that lock
  ended -- a request without one changes nothing): the supervisor shows a hidden window
  again only once it has not (``pending`` false). Never pending while no
  interactive sign-in is on, nor LOCK_PENDING_SECONDS after the lock: a page
  still signed in when its sign-in ended reaches the server within that
  (its event stream's reconnect, its session check: app.js, auth.js) and is
  sent to the sign-in page then; a window whose page already was the sign-in
  page (the session ended was another's at the window's address) never asks,
  and must not keep the window from opening.
* ``dropped`` -- files and links dropped on the window, captured by its shell
  (Linux and macOS): the supervisor read each file into its drop folder
  (``DOWNLOADPULSE_DESKTOP_DROPS``) under an opaque token. They are handed to
  the window's own page alone, whose current principal may add downloads
  (``desktop_drop``, bound by the edge), which takes each file once (GET
  /desktop/drops/{token}, ``take_drop``) and submits it as it submits a drop
  of its own -- the same kinds, ceilings, file selection and outcomes, under
  its own sign-in; nothing is submitted here. ``delivered`` says whether such
  a page was there; if not, the files are removed at once. A file not taken
  in DROP_KEEP_SECONDS is removed.

The two save operations are how a desktop save reaches the Save dialog only
the supervisor can show (a page and this backend have no window of their
own): the backend asks nothing of the supervisor -- the supervisor asks, on
its own loop, whether any save is waiting.

One JSON object per line in, ``{"id": <int>, "op": <name>, ...}``; one line
answers it, echoing ``id``. Anything else -- another operation, a malformed or
oversized line, an unexpected field -- is refused and changes nothing.

The end of the supervisor's pipe (an explicit Quit, or the supervisor gone)
stops this backend through its own shutdown: the interrupt uvicorn already
handles, so DownloadPulse's lifespan stops every owned executor as it always
does. A desktop backend without a verified channel does not start.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import signal
import stat
import threading
import time

logger = logging.getLogger("downloadpulse.desktop")

ENVIRONMENT = "DOWNLOADPULSE_DESKTOP_CONTROL"
# A saved destination (MAX_PATH) and its JSON fit, and a drop's names and links (op ``dropped``).
MAX_LINE = 262144
MAX_EVENTS = 100
# The journal's transfer lifecycle: what the tray's notices are made of.
LIFECYCLE = frozenset({"transfer.accepted", "transfer.queued", "transfer.transferring", "transfer.paused",
                       "transfer.completed", "transfer.failed", "transfer.cancelled"})
_FIELDS = {"status": {"id", "op"}, "events": {"id", "op", "after", "limit"},
           "pause": {"id", "op"}, "resume": {"id", "op"},
           "saves": {"id", "op"}, "saved": {"id", "op", "save", "path", "failed"}, "frame": {"id", "op"},
           "locale": {"id", "op"}, "appearance": {"id", "op"}, "show": {"id", "op"}, "quit_prompt": {"id", "op"},
           "release_prompt": {"id", "op"}, "released": {"id", "op", "nonce"},
           "park": {"id", "op"}, "unpark": {"id", "op"}, "lock": {"id", "op"}, "locked": {"id", "op"},
           "blank": {"id", "op"}, "blanked": {"id", "op"},
           "dropped": {"id", "op", "files", "refused", "failed", "skipped", "links"},
           "window_ticket": {"id", "op", "ticket"}}
# How long a desktop save waits for its destination: the supervisor's next
# look (its loop) and the person's own time in the dialog -- longer than the
# dialog's own limit (the supervisor's DIALOG_SECONDS, 600) and that look, so
# a dialog ended at its limit is answered as failed, never taken for a Cancel
# here first; shorter than the page's own wait (app.js DESKTOP_SAVE_TIMEOUT_MS).
DESTINATION_WAIT_SECONDS = 630
MAX_PATH = 4096


# What only the HTTP edge holds, bound by it at import (``bind_edge``, as
# ``services.event_bus.bind_publisher``): this module never imports the API.
# ``prompt_window(nonce) -> bool``: the quit prompt, sent to the window's own
# page alone; ``blank_window(nonce) -> bool``: the blank, to the window's own
# signed-in page alone; ``stats(application) -> dict``: the ``/api/stats`` counters.
# ``deliver_drop(drop) -> bool``: a drop on the window, to its own page alone.
_edge: dict = {"prompt_window": None, "prompt_release": None, "park_window": None, "blank_window": None,
               "stats": None, "deliver_drop": None}


def bind_edge(*, prompt_window, prompt_release, park_window, blank_window, stats, deliver_drop) -> None:
    _edge.update(prompt_window=prompt_window, prompt_release=prompt_release, park_window=park_window,
                 blank_window=blank_window, stats=stats, deliver_drop=deliver_drop)


# A drop on the window (op ``dropped``): token -> (name, when it is removed if
# not taken). Each file lies in the supervisor's drop folder under its token
# and is taken once by the window's page (``take_drop``). The bounds are the
# supervisor's own (desktop/supervisor.py DROP_FILES, DROP_LINKS, DROP_LINK_CHARS).
DROPS_ENVIRONMENT = "DOWNLOADPULSE_DESKTOP_DROPS"
DROP_KEEP_SECONDS = 300
DROP_FILES = 50
DROP_LINKS = 50
DROP_LINK_CHARS = 2048
DROP_NAME_CHARS = 255
_TOKEN = re.compile(r"[0-9a-f]{32}")
_DROP_LINK = re.compile(r"https?://[^\s\x00-\x1f\x7f]+", re.IGNORECASE)
_drops: dict[str, tuple[str, float]] = {}


def _drop_folder() -> str | None:
    folder = os.environ.get(DROPS_ENVIRONMENT)
    return folder if folder and os.path.isabs(folder) else None


def _discard_drop(token: str) -> None:
    _drops.pop(token, None)
    folder = _drop_folder()
    if folder:
        try:
            os.unlink(os.path.join(folder, token))
        except OSError:
            pass


def _expire_drops() -> None:
    now = time.monotonic()
    for token in [token for token, (_name, until) in _drops.items() if until <= now]:
        _discard_drop(token)


def _drop_name(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= DROP_NAME_CHARS and value not in {".", ".."}
            and not any(ch in value for ch in "/\\\x00"))


def _valid_drop(request: dict) -> dict | None:
    """The drop the supervisor said, as the page is handed it, or None when
    any part is not what the supervisor says (``take_dropped``)."""
    files, refused, links = request.get("files"), request.get("refused"), request.get("links")
    failed, skipped = request.get("failed"), request.get("skipped")
    if not (isinstance(files, list) and isinstance(refused, list) and isinstance(links, list)):
        return None
    if len(files) + len(refused) > DROP_FILES or len(links) > DROP_LINKS:
        return None
    for count in (failed, skipped):
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= 1_000_000:
            return None
    folder = _drop_folder()
    for item in files:
        if (not isinstance(item, dict) or set(item) != {"token", "name"} or not isinstance(item["token"], str)
                or not _TOKEN.fullmatch(item["token"]) or not _drop_name(item["name"]) or folder is None):
            return None
        try:
            if not stat.S_ISREG(os.lstat(os.path.join(folder, item["token"])).st_mode):
                return None
        except OSError:
            return None
    if not all(_drop_name(name) for name in refused):
        return None
    if not all(isinstance(link, str) and len(link) <= DROP_LINK_CHARS and _DROP_LINK.fullmatch(link)
               for link in links):
        return None
    return {"files": [{"token": item["token"], "name": item["name"]} for item in files],
            "refused": list(refused), "failed": failed, "skipped": skipped, "links": list(links)}


def take_drop(token) -> tuple[str, str] | None:
    """A dropped file the window's page takes (GET /desktop/drops/{token}):
    its path in the drop folder and its name, once; None for a token not
    pending (taken, removed, never given). The caller removes the file once
    it is sent."""
    _expire_drops()
    if not isinstance(token, str) or not _TOKEN.fullmatch(token) or token not in _drops:
        return None
    name, _until = _drops.pop(token)
    folder = _drop_folder()
    return (os.path.join(folder, token), name) if folder else None


# The window frame in the page's theme (``set_frame``, from PUT /desktop/frame):
# {"caption": "#rrggbb", "text": "#rrggbb", "dark": bool}, or None until the
# page has said. The supervisor reads it (op ``frame``) and colours the window's
# own frame with it (Windows: its title bar; macOS: the title bar's background).
_frame: dict | None = None
_HEX = re.compile(r"#[0-9a-f]{6}")


def set_frame(caption: str, text: str, dark: bool) -> dict:
    """Record the frame the page's theme asks for; a colour that is not
    ``#rrggbb`` is refused (``ValueError``)."""
    global _frame
    caption, text = str(caption).lower(), str(text).lower()
    if not (_HEX.fullmatch(caption) and _HEX.fullmatch(text)) or not isinstance(dark, bool):
        raise ValueError   # the route answers its own coded refusal (desktop.frame_invalid)
    _frame = {"caption": caption, "text": text, "dark": dark}
    return dict(_frame)


# The desktop saves waiting for their destination: number -> [offered name,
# future, handed out]. Kept and resolved on the application's own loop.
_saves: dict[int, list] = {}
_next_save = 0


class DestinationFailed(Exception):
    """The Save dialog itself failed (the supervisor said ``failed``): not
    the person's Cancel, and no destination."""


async def request_destination(name: str) -> str | None:
    """Where the person wants ``name`` saved, as their own Save dialog answers
    (the supervisor shows it when it next asks for ``saves``); None when they
    cancelled, or nothing answered in DESTINATION_WAIT_SECONDS;
    ``DestinationFailed`` when the dialog failed."""
    global _next_save
    _next_save += 1
    number = _next_save
    future = asyncio.get_running_loop().create_future()
    _saves[number] = [name, future, False]
    try:
        return await asyncio.wait_for(future, DESTINATION_WAIT_SECONDS)
    except TimeoutError:
        logger.warning("desktop save %s: no destination within %ss", number, DESTINATION_WAIT_SECONDS)
        return None
    finally:
        _saves.pop(number, None)


# A connected browser asked for the application (its Open DownloadPulse): the
# supervisor brings its window forward, as the tray's Open does, when it next
# asks (op ``show``). Asked twice before it looks is asked once.
_show_requested = False


# ── the window's own credential (AUDIT-1.0.16 AC-01 P2) ──────────────────────
# What lets the desktop window -- and only it -- approve a browser connection.
# The supervisor gives each shell launch one ticket (op ``window_ticket``), in
# its page's address fragment; the page redeems it once, within
# WINDOW_TICKET_SECONDS, for a 256-bit credential it keeps in its own
# origin-scoped sessionStorage and sends only as the ``X-DP-Window`` header of
# its own same-origin requests. Never a cookie: cookies are not port-isolated,
# and would go to any other listener on 127.0.0.1. A new launch's ticket ends
# the previous credential. Nothing here is persisted or logged.
WINDOW_TICKET_SECONDS = 60
_WINDOW_TICKET = re.compile(r"[A-Za-z0-9_-]{22}")
_window_ticket: tuple[str, float] | None = None
_window_credential: str | None = None


def issue_window_ticket(ticket: str) -> None:
    global _window_ticket, _window_credential
    _window_ticket, _window_credential = (ticket, time.monotonic() + WINDOW_TICKET_SECONDS), None


def window_ticket_outstanding(ticket: object) -> bool:
    """Whether ``ticket`` is the current launch's unexpired ticket, without
    redeeming it: the redemption's costlier admission (the peer's account) runs
    only for its holder, never for any local caller that names the port."""
    current = _window_ticket
    return (current is not None and isinstance(ticket, str) and current[1] > time.monotonic()
            and secrets.compare_digest(current[0].encode(), ticket.encode()))


def redeem_window_ticket(ticket: object) -> str | None:
    """The window's credential for the current launch's ticket, exactly once."""
    global _window_ticket, _window_credential
    if not window_ticket_outstanding(ticket):
        return None
    _window_ticket = None
    _window_credential = secrets.token_urlsafe(32)
    return _window_credential


def window_credential_valid(value: object) -> bool:
    current = _window_credential
    return current is not None and isinstance(value, str) and secrets.compare_digest(current.encode(),
                                                                                       value.encode())


def request_show() -> None:
    """Ask the supervisor to bring the window forward on its next look."""
    global _show_requested
    _show_requested = True


# The window's quit prompt (op ``quit_prompt``): the nonce of the one prompt
# pending, which only the window's own page was sent; and whether the person
# confirmed it (POST /desktop/quit, ``request_quit``), until the supervisor
# next asks (op ``show``: ``quit``).
_quit_nonce: str | None = None
_quit_requested = False


# Show in folder (POST /desktop/reveal): the one completed download waiting for
# the supervisor's next look (op ``show``: ``reveal``), as
# ``ApplicationService.completed_location`` resolved it -- never a path a page
# sent. Asked again before it looks: the latest is shown.
_reveal: dict | None = None


def request_reveal(path: str, folder: bool) -> None:
    """Ask the supervisor to show ``path`` in the file manager on its next look:
    a folder opened (``folder``), or a file's folder with the file selected."""
    global _reveal
    if not isinstance(path, str) or not os.path.isabs(path) or len(path) > MAX_PATH or not isinstance(folder, bool):
        raise ValueError(path)
    _reveal = {"path": path, "folder": folder}


def request_quit(nonce) -> bool:
    """Quit, as the window's page confirmed it: only with the nonce of the
    prompt pending, and only once (that prompt is then answered). False -- and
    nothing changes -- without one."""
    global _quit_nonce, _quit_requested
    pending = _quit_nonce
    if not pending or not isinstance(nonce, str) or len(nonce) > 128 \
            or not hmac.compare_digest(nonce.encode("utf-8"), pending.encode("utf-8")):
        return False
    _quit_nonce, _quit_requested = None, True
    return True


# The window's release (op ``release_prompt``): the nonce of the one prompt
# pending; the page's answer to it, ``{"releasable", "state"}``, until the
# supervisor takes it (op ``show``: ``release``) and, if it releases, says so
# (op ``released``); then the state the relaunched page takes once
# (``take_restore``), with the journal position at the release.
_release_nonce: str | None = None
_release_answer: dict | None = None
_release_handed: bool = False
_restore: dict | None = None
# The page's state is the page's own record of what it showed: bounded, and
# only ever handed back to the window's own page.
MAX_WINDOW_STATE = 262144


def _nonce_matches(nonce, pending: str | None) -> bool:
    return bool(pending) and isinstance(nonce, str) and len(nonce) <= 128 \
        and hmac.compare_digest(nonce.encode("utf-8"), pending.encode("utf-8"))


def answer_release(nonce, releasable: bool, state: dict) -> bool:
    """The window page's answer to the release prompt pending: whether nothing
    would be lost, and the state it would come back to. False -- and nothing
    changes -- without that prompt's nonce, or for a state that is not a
    bounded JSON object."""
    global _release_answer, _release_handed
    if not _nonce_matches(nonce, _release_nonce) or not isinstance(releasable, bool) or not isinstance(state, dict) \
            or len(json.dumps(state, separators=(",", ":"))) > MAX_WINDOW_STATE:
        return False
    _release_answer, _release_handed = {"releasable": releasable, "state": state}, False
    return True


def restore_pending() -> bool:
    """Whether a released window's state waits for its relaunched page (read,
    never taken): the page that loads next is that relaunch, opened from the
    tray, not a cold start."""
    return _restore is not None


def take_restore() -> dict | None:
    """The state a released window comes back to, with the journal position at
    its release: handed once, to the relaunched window's page; None otherwise
    (an ordinary reload, a fresh launch)."""
    global _restore
    restore, _restore = _restore, None
    return restore


# A parked window (op ``park``): None, "asked" (its page was told to leave) or
# "arrived" (the parked page is waiting, ``wait_unparked``); and the Open the
# parked page waits for (op ``unpark``).
PARKED_WAIT_SECONDS = 25.0
_parked: str | None = None
_unparked: asyncio.Event | None = None


def parked() -> bool:
    """Whether the window's page is parked (asked to leave, or waiting)."""
    return _parked is not None


async def wait_unparked() -> bool:
    """The parked page's wait (GET /desktop/parked): True once Open asks for
    the application again -- or at once when nothing is parked (the page goes
    back) -- False after PARKED_WAIT_SECONDS, when the page asks again."""
    global _parked
    if _parked is None or _unparked is None:
        return True
    _parked, event = "arrived", _unparked
    try:
        await asyncio.wait_for(event.wait(), PARKED_WAIT_SECONDS)
    except TimeoutError:
        return False
    return True


def end_park() -> None:
    """The run ends (the supervisor's pipe closed): a parked page's wait is
    answered now, so no request is left open to hold this backend's shutdown."""
    global _parked, _unparked
    event, _parked, _unparked = _unparked, None, None
    if event is not None:
        event.set()


# The window's lock (op ``lock``): when a lock ended the window's sign-in
# while its page has not reached the sign-in page since (``window_signed_out``),
# on the monotonic clock; None otherwise. Pending at most LOCK_PENDING_SECONDS:
# longer than any page still signed in takes to hear from the server (its
# event stream reconnects every 10 s, its session is checked every 60 s).
# ``_lock_ended``: the fingerprints of the window sessions the lock ended --
# only a page that still holds one of their cookies is the page that was
# locked (``window_signed_out``).
_lock_pending: float | None = None
_lock_ended: frozenset[bytes] = frozenset()
LOCK_PENDING_SECONDS = 120.0


def window_signed_out(session_token: str) -> bool:
    """The window's own page asked for the sign-in page (GET /login at the
    window's address) with the cookie of a window session the lock ended:
    nothing it showed signed in is left to be shown again (op ``locked``).

    Anything else changes nothing -- a request with no cookie, or with any
    other one (R1-1, 1.0.12 audit): another program on the computer, or a
    web page sending a plain GET to the window's port, holds no cookie of the
    window's own store, so it cannot mark a closed window ready to be shown.
    Whether it cleared the pending lock."""
    global _lock_pending, _lock_ended
    if _lock_pending is None or not session_token:
        return False
    from auth.sessions import session_store
    if session_store.fingerprint(session_token) not in _lock_ended:
        return False
    _lock_pending, _lock_ended = None, frozenset()
    return True


# The window's blank (op ``blank``): the nonce of the one blank pending, which
# only the window's own signed-in page was sent; and whether that page has
# acknowledged it (POST /desktop/blanked, ``acknowledge_blank``), read by the
# supervisor (op ``blanked``). A new blank replaces the earlier one.
_blank_nonce: str | None = None
_blank_acknowledged = False


def acknowledge_blank(nonce) -> bool:
    """The window page's word that its blank is drawn: only with the nonce of
    the blank pending, and only once. False -- and nothing changes -- without
    one. It covers nothing and shows nothing: the page blanked itself."""
    global _blank_nonce, _blank_acknowledged
    if not _nonce_matches(nonce, _blank_nonce):
        return False
    _blank_nonce, _blank_acknowledged = None, True
    return True


class ChannelRefused(RuntimeError):
    """The desktop backend's control channel is absent or not two private pipes."""


def _pipe(value: str, mode: str):
    """One inherited pipe end, verified to be a pipe and kept from every later child."""
    number = int(value)
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileType.argtypes = [wintypes.HANDLE]
        kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        if kernel32.GetFileType(number) != 3:   # FILE_TYPE_PIPE
            raise ChannelRefused("the desktop control handle is not a pipe")
        kernel32.SetHandleInformation(number, 1, 0)   # HANDLE_FLAG_INHERIT off
        number = msvcrt.open_osfhandle(number, os.O_RDONLY if mode == "rb" else os.O_WRONLY)
    elif not stat.S_ISFIFO(os.fstat(number).st_mode):
        raise ChannelRefused("the desktop control descriptor is not a pipe")
    os.set_inheritable(number, False)
    return os.fdopen(number, mode, buffering=0)


def open_channel():
    """The two pipe ends named by ``DOWNLOADPULSE_DESKTOP_CONTROL`` ("<in>,<out>"),
    removed from the environment so nothing this backend starts sees it; or
    ``ChannelRefused``."""
    named = os.environ.pop(ENVIRONMENT, "")
    try:
        inbound, outbound = named.split(",")
        return _pipe(inbound, "rb"), _pipe(outbound, "wb")
    except (ValueError, OSError) as exc:
        raise ChannelRefused(f"the desktop control channel cannot be used: {exc}") from None


# What the tray counts as active: transfers at work and extractions running.
# A paused transfer is not active (the statistics' ``active_operations`` counts
# it with its work); it is what Resume All brings back.
WORKING_STATUSES = ("downloading", "processing", "uploading")


def _project_status(stats: dict) -> dict:
    by_status = stats.get("by_status") or {}
    active = sum(int(by_status.get(status) or 0) for status in WORKING_STATUSES) + int(stats.get("extracting_count") or 0)
    return {"active": active, "queued": int(stats.get("queued_downloads") or 0),
            "errors": int(stats.get("error_count") or 0), "completed": int(stats.get("completed_count") or 0),
            "paused": bool(stats.get("paused"))}


def _project_event(item: dict) -> dict:
    return {"id": int(item["id"]), "type": item["type"], "outcome": item.get("outcome"),
            "transfer_id": item.get("transfer_id"), "name": item.get("name"), "occurred_at": item.get("occurred_at")}


async def answer(application, request) -> dict:
    """The answer to one request; a refusal for anything outside its operations (``_FIELDS``)."""
    global _show_requested, _quit_requested, _reveal, _quit_nonce
    global _release_nonce, _release_answer, _release_handed, _restore, _parked, _unparked, _lock_pending, _lock_ended
    global _blank_nonce, _blank_acknowledged
    if not isinstance(request, dict) or not isinstance(request.get("id"), int) or isinstance(request.get("id"), bool):
        return {"id": None, "error": "refused"}
    ident, op = request["id"], request.get("op")
    if not isinstance(op, str) or op not in _FIELDS or set(request) - _FIELDS[op]:
        return {"id": ident, "error": "refused"}
    if op == "status":
        from application.desktop_listener import configured_port, listener
        return {"id": ident, "status": {**_project_status(await _edge["stats"](application)),
                                        "local_port": listener.state(configured_port())}}
    if op in {"pause", "resume"}:
        result = await (application.pause_all() if op == "pause" else application.resume_all())
        return {"id": ident, "ok": bool(result.get("ok")), "paused": bool(result.get("paused"))}
    if op == "show":
        asked, _show_requested = _show_requested, False
        quit_confirmed, _quit_requested = _quit_requested, False
        reveal, _reveal = _reveal, None
        release = None
        if _release_answer is not None and not _release_handed:
            release, _release_handed = {"nonce": _release_nonce, "releasable": _release_answer["releasable"]}, True
        return {"id": ident, "show": asked, "quit": quit_confirmed, "reveal": reveal, "release": release}
    if op == "quit_prompt":
        # A new prompt replaces any earlier one: only its nonce is accepted.
        _quit_nonce = nonce = secrets.token_urlsafe(32)
        if _edge["prompt_window"] is None or not await _edge["prompt_window"](nonce):
            _quit_nonce = None                      # no window page to ask
        return {"id": ident, "prompted": _quit_nonce is not None}
    if op == "release_prompt":
        # A new prompt replaces any earlier one and its answer: only its nonce is accepted.
        _release_nonce, _release_answer = secrets.token_urlsafe(32), None
        if _edge["prompt_release"] is None or not await _edge["prompt_release"](_release_nonce):
            _release_nonce = None                   # no window page to ask
        return {"id": ident, "prompted": _release_nonce is not None}
    if op == "released":
        # The journal position first: the check and the keeping below happen with
        # nothing awaited between them, so an answer the page sends meanwhile can
        # never be kept in place of the one the supervisor was handed.
        from db import event_journal
        from db.database import get_db
        async with get_db() as db:
            since = await event_journal.latest_id(db)
        # Only on the answer the supervisor was handed, and only a releasable one.
        if _release_answer is None or not _release_handed or not _release_answer["releasable"] \
                or not _nonce_matches(request.get("nonce"), _release_nonce):
            return {"id": ident, "error": "refused"}
        _restore = {"state": _release_answer["state"], "since": since}
        _release_nonce, _release_answer = None, None
        return {"id": ident, "ok": True}
    if op == "park":
        # Only a window just released on its page's answer (its state kept) is parked.
        try:
            told = _restore is not None and _edge["park_window"] is not None and await _edge["park_window"]()
        except Exception:  # noqa: BLE001 -- a failed telling is no page told
            logger.exception("the window's page could not be told to park")
            told = False
        if not told:
            _restore = None                         # no page to take it: the window stays as it was
            return {"id": ident, "parked": False}
        _parked, _unparked = "asked", asyncio.Event()
        return {"id": ident, "parked": True}
    if op == "unpark":
        state, event = _parked, _unparked
        _parked, _unparked = None, None
        if state == "asked":
            # The parked page had not arrived: the application's page never left, or was
            # still on its way (it then comes back without the kept state, as a cold start).
            _restore = None
        if event is not None:
            event.set()
        return {"id": ident, "parked": state == "arrived"}
    if op == "lock":
        # Ended and marked with nothing awaited between: the window's page can
        # only reach the sign-in page (``window_signed_out``) after both.
        from auth.sessions import session_store
        ended = session_store.revoke_window()
        if ended:
            # Closed again before the page got there: its earlier cookie still counts.
            still = _lock_pending is not None and time.monotonic() - _lock_pending < LOCK_PENDING_SECONDS
            _lock_ended = (_lock_ended if still else frozenset()) | ended
            _lock_pending = time.monotonic()
        return {"id": ident, "ended": len(ended)}
    if op == "blank":
        # A new blank replaces any earlier one and its acknowledgement: only its nonce is accepted.
        _blank_nonce, _blank_acknowledged = secrets.token_urlsafe(32), False
        try:
            told = _edge["blank_window"] is not None and await _edge["blank_window"](_blank_nonce)
        except Exception:  # noqa: BLE001 -- a failed telling is no page told
            logger.exception("the window's page could not be told to blank itself")
            told = False
        if not told:
            _blank_nonce = None                     # no signed-in window page to blank
        return {"id": ident, "told": bool(told)}
    if op == "blanked":
        return {"id": ident, "blanked": _blank_acknowledged}
    if op == "locked":
        from auth.policy import interactive_auth_enabled
        from core.config import get_settings
        # Sign-in turned off since (a browser cleared the password): the page
        # has nothing to sign in to, so nothing is pending.
        pending = _lock_pending is not None and time.monotonic() - _lock_pending < LOCK_PENDING_SECONDS
        return {"id": ident, "pending": pending and interactive_auth_enabled(get_settings())}
    if op == "dropped":
        _expire_drops()
        drop = _valid_drop(request)
        if drop is None:
            for item in request.get("files") if isinstance(request.get("files"), list) else []:
                if isinstance(item, dict) and isinstance(item.get("token"), str) and _TOKEN.fullmatch(item["token"]):
                    _discard_drop(item["token"])
            return {"id": ident, "error": "refused"}
        until = time.monotonic() + DROP_KEEP_SECONDS
        for item in drop["files"]:
            _drops[item["token"]] = (item["name"], until)
        delivered = bool(await _edge["deliver_drop"](drop))
        if not delivered:
            for item in drop["files"]:
                _discard_drop(item["token"])
        return {"id": ident, "delivered": delivered}
    if op == "window_ticket":
        # A shell is about to be launched with this ticket in its page's address (AUDIT-1.0.16
        # AC-01 P2): its page redeems it once for the window's own credential.
        ticket = request.get("ticket")
        if not isinstance(ticket, str) or not _WINDOW_TICKET.fullmatch(ticket):
            return {"id": ident, "error": "refused"}
        issue_window_ticket(ticket)
        return {"id": ident, "ok": True}
    if op == "frame":
        return {"id": ident, "frame": dict(_frame) if _frame else None}
    if op == "locale":
        # The language the desktop application's interface is shown in: its one person is the default
        # Admin (it is always Standalone), so that account's own choice, else the installation's
        # default -- what the page shows. The tray and notices follow it while the application runs.
        from auth.accounts import DEFAULT_ADMIN_ID
        from services.account_appearance import load_locale
        return {"id": ident, "locale": (await load_locale(DEFAULT_ADMIN_ID))["locale"]}
    if op == "appearance":
        # The interface's mode (dark or light), the default Admin's as for ``locale``: the
        # supervisor gives the window's shell that background before its page paints (1.0.5).
        from auth.accounts import DEFAULT_ADMIN_ID
        from services.account_appearance import load
        return {"id": ident, "mode": (await load(DEFAULT_ADMIN_ID))["mode"]}
    if op == "saves":
        waiting = [(number, entry) for number, entry in sorted(_saves.items()) if not entry[2]]
        for _number, entry in waiting:
            entry[2] = True                         # handed out once
        return {"id": ident, "saves": [{"save": number, "name": entry[0]} for number, entry in waiting]}
    if op == "saved":
        number, path, failed = request.get("save"), request.get("path"), request.get("failed", False)
        if not isinstance(number, int) or isinstance(number, bool) or number not in _saves \
                or not (path is None or (isinstance(path, str) and 0 < len(path) <= MAX_PATH and os.path.isabs(path))) \
                or not isinstance(failed, bool) or (failed and path is not None):
            return {"id": ident, "error": "refused"}
        future = _saves[number][1]
        if not future.done():
            if failed:
                future.set_exception(DestinationFailed())
            else:
                future.set_result(path)
        return {"id": ident, "ok": True}
    after, limit = request.get("after"), request.get("limit", MAX_EVENTS)
    if (after is not None and (not isinstance(after, int) or isinstance(after, bool) or after < 0)) \
            or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_EVENTS:
        return {"id": ident, "error": "refused"}
    from db import event_journal
    from db.database import get_db
    async with get_db() as db:
        if after is None:   # the cursor to start from: no history is replayed as notices
            return {"id": ident, "cursor": await event_journal.latest_id(db), "events": []}
        page = await event_journal.page(db, limit=limit, before=None, snapshot=None, category="transfer",
                                        severity=None, since=None, search=None, after=after)
    items = sorted(page["items"], key=lambda item: item["id"])
    cursor = max([after, *(item["id"] for item in items)])
    return {"id": ident, "cursor": cursor,
            "events": [_project_event(item) for item in items
                       if item["type"] in LIFECYCLE or item.get("outcome") == "resumed"]}


def serve(application, loop: asyncio.AbstractEventLoop, channel) -> threading.Thread:
    """Answer the supervisor until its pipe ends, then stop this backend."""
    inbound, outbound = channel

    def run() -> None:
        try:
            while True:
                line = inbound.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    reply = {"id": None, "error": "refused"}
                    if not line.endswith(b"\n"):   # an oversized line: its rest is no request either
                        while (rest := inbound.readline(MAX_LINE + 1)) and not rest.endswith(b"\n"):
                            pass
                else:
                    try:
                        request = json.loads(line)
                    except ValueError:
                        request = None
                    try:
                        reply = asyncio.run_coroutine_threadsafe(answer(application, request), loop).result()
                    except Exception:  # noqa: BLE001 -- the owner's failure, never the channel's end
                        logger.exception("desktop control request failed")
                        reply = {"id": request.get("id") if isinstance(request, dict) else None, "error": "failed"}
                outbound.write(json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n")
        except OSError:
            pass
        finally:
            for end in (inbound, outbound):
                try:
                    end.close()
                except OSError:
                    pass
            logger.info("Desktop supervisor channel closed; stopping")
            loop.call_soon_threadsafe(end_park)
            loop.call_soon_threadsafe(signal.raise_signal, signal.SIGINT)

    thread = threading.Thread(target=run, name="desktop-control", daemon=True)
    thread.start()
    return thread
