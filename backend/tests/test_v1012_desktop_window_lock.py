"""1.0.12 MAC-04: closing the desktop window to the tray ends the window's own
sign-in, so opening it again asks for the password; a new run starts signed out.

The backend's half, on a real desktop backend started as the supervisor starts
it (its two private pipes, its internal port, Local Port relaying to it), over
real sockets and the real sign-in form:

* a session signed in at the window's own address is the window's
  (``SessionRecord.window``); one signed in through Local Port, or on a
  server installation, is not;
* the supervisor's op ``lock`` ends exactly the window's sessions -- and their
  live event streams -- and nothing else: a browser's session through Local
  Port, a paired browser extension's token and the transfer controls are
  untouched; with no password there is nothing to end;
* op ``locked`` stays pending until the window's own page asks for the
  sign-in page with the cookie of the session the lock ended (a browser
  through Local Port asking says nothing; a cookieless or foreign request at
  the window's own address says nothing either: R1-1), and is never pending
  while sign-in is off;
* nothing but the control channel can end the window's sessions;
* a new run (the backend started again) does not know any earlier session.
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(ROOT))

from application import desktop_control  # noqa: E402
from auth.models import Principal  # noqa: E402
from auth.sessions import SessionStore  # noqa: E402
from core.ports import free_port  # noqa: E402
from test_auth_sessions import account  # noqa: E402
from test_browser_pairing import Person, extension  # noqa: E402
from test_v109_browser_local_port import pair_in_window  # noqa: E402
from test_v114_desktop_control import PASSWORD, Backend  # noqa: E402


# ── the store ────────────────────────────────────────────────────────────────

def test_revoke_window_ends_only_the_windows_sessions_and_says_which():
    store = SessionStore()
    announced = []
    store.on_revocation(lambda changed, account_id, ended: announced.append((changed, account_id, ended)))
    principal = Principal.password_session(account("operator"))
    window, _ = store.create(principal, lifetime_seconds=3600, window=True)
    browser, _ = store.create(principal, lifetime_seconds=3600)
    assert store.resolve(window).window is True and store.resolve(browser).window is False

    assert store.revoke_window() == frozenset({store.fingerprint(window)})
    assert store.resolve(window) is None and store.resolve(browser) is not None
    assert announced == [(frozenset({store.fingerprint(window)}), None, True)]
    # Nothing left to end: no-op, nothing announced.
    assert store.revoke_window() == frozenset() and len(announced) == 1


def test_a_role_change_keeps_a_window_session_the_windows():
    store = SessionStore()
    person = account("operator")
    window, _ = store.create(Principal.password_session(person), lifetime_seconds=3600, window=True)
    store.rebind_account(person)
    assert store.resolve(window).window is True
    assert len(store.revoke_window()) == 1


def test_a_new_run_knows_no_earlier_window_session():
    # Sessions live only in the backend's memory, under a per-process key: the
    # desktop's Quit ends the backend, so its next run is signed out on every
    # platform, whatever cookie the window's own store kept.
    before = SessionStore()
    token, _ = before.create(Principal.password_session(account("operator")), lifetime_seconds=3600, window=True)
    assert SessionStore().resolve(token) is None


# ── the control channel, alone ──────────────────────────────────────────────

@pytest.fixture
def control(monkeypatch):
    monkeypatch.setattr(desktop_control, "_lock_pending", None)
    monkeypatch.setattr(desktop_control, "_lock_ended", frozenset())
    return desktop_control


class Untouchable:
    """An application no lock may reach: any use of it fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"the lock reached the application: {name}")


def _settings(monkeypatch, *, password: bool):
    import core.config
    monkeypatch.setattr(core.config, "get_settings",
                        lambda: SimpleNamespace(auth_password_enabled=password, auth_oidc_enabled=False))


@pytest.mark.asyncio
async def test_lock_ends_the_windows_sessions_and_holds_its_page_until_it_signs_out(control, monkeypatch):
    from auth.sessions import session_store
    _settings(monkeypatch, password=True)
    session_store.clear()
    principal = Principal.password_session(account("operator"))
    window, _ = session_store.create(principal, lifetime_seconds=3600, window=True)
    browser, _ = session_store.create(principal, lifetime_seconds=3600)
    try:
        app = Untouchable()                          # no transfer, pause or other owner is asked
        assert await control.answer(app, {"id": 1, "op": "locked"}) == {"id": 1, "pending": False}
        assert await control.answer(app, {"id": 2, "op": "lock"}) == {"id": 2, "ended": 1}
        assert session_store.resolve(window) is None and session_store.resolve(browser) is not None
        assert await control.answer(app, {"id": 3, "op": "locked"}) == {"id": 3, "pending": True}
        # Closed again before the page got there: still pending (nothing ended this time).
        assert await control.answer(app, {"id": 4, "op": "lock"}) == {"id": 4, "ended": 0}
        assert (await control.answer(app, {"id": 5, "op": "locked"}))["pending"] is True
        # R1-1: no cookie, or any cookie but the ended window session's, clears nothing.
        assert control.window_signed_out("") is False
        assert control.window_signed_out(browser) is False
        assert control.window_signed_out("not-a-session") is False
        assert (await control.answer(app, {"id": 51, "op": "locked"}))["pending"] is True
        assert control.window_signed_out(window) is True
        assert (await control.answer(app, {"id": 6, "op": "locked"}))["pending"] is False
        # Extra fields are refused and change nothing.
        assert await control.answer(app, {"id": 7, "op": "lock", "all": True}) == {"id": 7, "error": "refused"}
        assert await control.answer(app, {"id": 8, "op": "locked", "pending": False}) == {"id": 8, "error": "refused"}
        assert session_store.resolve(browser) is not None
    finally:
        session_store.clear()


@pytest.mark.asyncio
async def test_with_no_password_there_is_nothing_to_lock_and_nothing_is_ever_pending(control, monkeypatch):
    from auth.sessions import session_store
    session_store.clear()
    _settings(monkeypatch, password=False)
    assert await control.answer(Untouchable(), {"id": 1, "op": "lock"}) == {"id": 1, "ended": 0}
    assert (await control.answer(Untouchable(), {"id": 2, "op": "locked"}))["pending"] is False
    # Sign-in turned off after a lock (a browser cleared the password): nothing to wait for.
    monkeypatch.setattr(control, "_lock_pending", time.monotonic())
    assert (await control.answer(Untouchable(), {"id": 3, "op": "locked"}))["pending"] is False


@pytest.mark.asyncio
async def test_a_page_that_never_asks_for_the_sign_in_page_holds_the_window_only_for_a_bound(control, monkeypatch):
    # G9-R-1 N2: the session ended was another's at the window's address (a browser opened there by
    # hand) while the window's own page already sat on the sign-in page, which never asks again.
    # A page still signed in would have reached the server long before the bound.
    from auth.sessions import session_store
    _settings(monkeypatch, password=True)
    session_store.clear()
    session_store.create(Principal.password_session(account("operator")), lifetime_seconds=3600, window=True)
    try:
        assert (await control.answer(Untouchable(), {"id": 1, "op": "lock"}))["ended"] == 1
        assert (await control.answer(Untouchable(), {"id": 2, "op": "locked"}))["pending"] is True
        assert control.LOCK_PENDING_SECONDS == 120.0
        monkeypatch.setattr(control, "_lock_pending", time.monotonic() - control.LOCK_PENDING_SECONDS)
        assert (await control.answer(Untouchable(), {"id": 3, "op": "locked"}))["pending"] is False
    finally:
        session_store.clear()


def test_only_the_control_channel_ends_the_windows_sessions():
    callers = sorted(path.relative_to(BACKEND).as_posix() for path in BACKEND.rglob("*.py")
                     if "tests" not in path.parts and "revoke_window(" in path.read_text(encoding="utf-8"))
    assert callers == ["application/desktop_control.py", "auth/sessions.py"], callers
    source = (BACKEND / "application" / "desktop_control.py").read_text(encoding="utf-8")
    assert source.count("session_store.revoke_window()") == 1
    # Every place a session is signed in asks whether it is the window's.
    created = [(path.name, len(re.findall(r"session_store\.create\(", text)), text.count("window_session(request)"))
               for path in (BACKEND / "api").glob("*.py")
               if "session_store.create(" in (text := path.read_text(encoding="utf-8"))]
    assert created and all(made == tagged for _name, made, tagged in created), created


# ── a real desktop backend ──────────────────────────────────────────────────

async def _stream_until(person: Person, event: str, timeout: float = 15) -> bool:
    """Whether the person's live event stream says ``event`` before it ends."""
    async with person.http.get(person.server.base + "/api/events/stream",
                               headers={"Accept": "text/event-stream"}) as reply:
        assert reply.status == 200
        try:
            async with asyncio.timeout(timeout):
                async for line in reply.content:
                    if line.decode().strip() == f"event: {event}":
                        return True
        except TimeoutError:
            return False
    return False


@pytest.mark.asyncio
async def test_closing_to_the_tray_ends_the_windows_sign_in_and_nothing_else(tmp_path):
    local_port = free_port()
    backend = Backend(tmp_path, config_extra={"desktop_local_port": local_port})
    backend.env = {**backend.env, "DOWNLOADPULSE_DESKTOP_PORT": str(backend.port)}
    await backend.start()
    people = []
    try:
        assert await backend.ready()
        window_address = SimpleNamespace(base=f"http://127.0.0.1:{backend.port}")      # the window's own
        local_address = SimpleNamespace(base=f"http://127.0.0.1:{local_port}")         # Local Port
        window = await Person.sign_in(window_address, "owner", PASSWORD)
        browser = await Person.sign_in(local_address, "owner", PASSWORD)
        people += [window, browser]
        # Approved where the desktop approves every browser: its window (AUDIT-1.0.16 AC-01 P2).
        token, _token_id = await pair_in_window(local_address, window, backend)
        ask = backend.channel.ask

        # The window's live event stream is open when it is closed to the tray.
        stream = asyncio.ensure_future(_stream_until(window, "session_ended"))
        await asyncio.sleep(1)
        assert (await ask("locked"))["pending"] is False
        locked = await ask("lock")
        assert locked["ended"] == 1, locked
        assert await stream, "the window's event stream did not end with its session"

        # The window's sign-in is over; everything else is as it was.
        assert (await window.call("GET", "/api/auth/session"))[0] == 401
        status, session = await browser.call("GET", "/api/auth/session")
        assert status == 200 and session["authenticated"] is True, session
        assert (await extension(local_address, "GET", "/api/browser/v1/session", token))[0] == 200
        status, stats = await browser.call("GET", "/api/stats")
        assert status == 200 and stats.get("paused") is not True, stats
        assert (await ask("status"))["status"]["paused"] is False

        # The window may be shown again only once its own page asks for the sign-in page:
        # a browser through Local Port asking says nothing.
        assert (await ask("locked"))["pending"] is True
        async with browser.http.get(local_address.base + "/login?next=%2F", allow_redirects=False) as reply:
            assert reply.status == 303          # signed in there: sent back, and the window is still pending
        async with aiohttp.ClientSession() as anonymous:
            async with anonymous.get(local_address.base + "/login") as reply:
                assert reply.status == 200
        assert (await ask("locked"))["pending"] is True
        # R1-1: a cookieless GET at the window's OWN address -- any other program on the
        # computer, or a web page's plain GET -- is not the locked page: nothing is cleared.
        async with aiohttp.ClientSession() as anonymous:
            async with anonymous.get(window_address.base + "/login",
                                     headers={"Origin": "https://evil.example"}) as reply:
                assert reply.status == 200
            # Nor does a cookie that is not the ended window session's.
            async with anonymous.get(window_address.base + "/login",
                                     headers={"Cookie": "downloadpulse-session=forged"}) as reply:
                assert reply.status == 200
        assert (await ask("locked"))["pending"] is True
        # The window's own page, still holding its ended session's cookie, does.
        async with window.http.get(window_address.base + "/login?next=%2F", allow_redirects=False) as reply:
            assert reply.status == 200 and 'name="csrf_token"' in await reply.text()
        assert (await ask("locked"))["pending"] is False

        # Signed in again in the window: a new window session, ended by the next close.
        again = await Person.sign_in(window_address, "owner", PASSWORD)
        people.append(again)
        assert (await ask("lock"))["ended"] == 1
        assert (await again.call("GET", "/api/auth/session"))[0] == 401
        # Closed twice in a row: nothing more to end; the browser is still signed in.
        assert (await ask("lock"))["ended"] == 0
        assert (await browser.call("GET", "/api/auth/session"))[0] == 200
    finally:
        for person in people:
            await person.close()
        await backend.stop()


@pytest.mark.asyncio
async def test_a_new_run_of_the_desktop_starts_signed_out(tmp_path):
    first = Backend(tmp_path)
    first.env = {"DOWNLOADPULSE_DESKTOP_PORT": str(first.port)}
    await first.start()
    window = None
    try:
        assert await first.ready()
        window = await Person.sign_in(SimpleNamespace(base=f"http://127.0.0.1:{first.port}"), "owner", PASSWORD)
        assert (await window.call("GET", "/api/auth/session"))[0] == 200
    finally:
        await first.stop()                       # Quit: the channel closes, the backend stops itself
    assert first.owned.process.returncode is not None
    second = Backend(tmp_path)
    second.port = first.port                     # the window's address is kept between launches
    second.env = {"DOWNLOADPULSE_DESKTOP_PORT": str(second.port)}
    await second.start()
    try:
        assert await second.ready()
        # The cookie the window's store kept (macOS and Windows keep it) names nothing now.
        assert (await window.call("GET", "/api/auth/session"))[0] == 401
        async with window.http.get(f"http://127.0.0.1:{second.port}/", allow_redirects=False,
                                   headers={"Accept": "text/html"}) as reply:
            assert reply.status == 303 and reply.headers["Location"].startswith("/login")
    finally:
        await window.close()
        await second.stop()


@pytest.mark.asyncio
async def test_a_server_installation_has_no_window_sessions(tmp_path):
    backend = Backend(tmp_path, desktop=False, channel=False)
    await backend.start()
    person = None
    try:
        assert await backend.ready()
        person = await Person.sign_in(SimpleNamespace(base=f"http://127.0.0.1:{backend.port}"), "owner", PASSWORD)
        # No desktop, no window: the real store in that process is not reachable here, so the
        # contract is read at the owner -- a server request is never the window's.
        from api.auth_routes import window_session
        from core import config
        assert config.desktop_installation() is False
        assert window_session(SimpleNamespace(client=("127.0.0.1", 50000), headers={})) is False
        assert (await person.call("GET", "/api/auth/session"))[0] == 200
    finally:
        if person is not None:
            await person.close()
        await backend.stop()


# ── the supervisor's half ───────────────────────────────────────────────────

from desktop import supervisor  # noqa: E402
from test_v103_desktop_lifecycle import Running, Words, _stop, _until  # noqa: E402
from test_v105_desktop_window_release import Channel as ReleaseChannel, TestWindow, Tray  # noqa: E402


class LockChannel(ReleaseChannel):
    """The backend's channel with the window's lock: ``lock`` ends the window's
    session while ``signed_in`` and makes its page pending until it arrives on
    the sign-in page -- ``arrives`` seconds after the lock (None: never, until
    ``page_arrives()``). ``order`` records lock, locked answers and the shell's
    calls as they happen, with whether the page was pending."""

    def __init__(self, *, signed_in=True, arrives=0.05, **kwargs):
        super().__init__(**kwargs)
        self.signed_in, self.arrives, self.pending, self.order = signed_in, arrives, False, []

    def page_arrives(self):
        self.pending = False

    async def ask(self, op, **fields):
        if op == "lock":
            self.asked.append((op, fields))
            self.order.append("lock")
            ended, self.signed_in = int(self.signed_in), False
            if ended:
                self.pending = True
                if self.arrives is not None:
                    asyncio.get_running_loop().call_later(self.arrives, self.page_arrives)
            return {"ended": ended}
        if op == "locked":
            self.asked.append((op, fields))
            self.order.append(f"locked:{self.pending}")
            return {"pending": self.pending}
        return await super().ask(op, **fields)


class OrderedShell:
    def __init__(self, shell, channel):
        self.inner, self.channel = shell, channel

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def call(self, method, data=None):
        self.channel.order.append(f"{method}:{'pending' if self.channel.pending else 'settled'}")
        return await self.inner.call(method, data)


@pytest.fixture
def quick_lock(monkeypatch):
    monkeypatch.setattr(supervisor, "LOCK_SECONDS", 0.5)
    monkeypatch.setattr(supervisor, "LOCK_POLL_SECONDS", 0.02)
    monkeypatch.setattr(supervisor, "LOCK_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "clear_cookie_store", lambda runtime: None)


async def _locking(channel, *, tray_shown=True, release_allowed=False, park=False):
    window = TestWindow()
    await window.spawn(0)
    window.shell = OrderedShell(window.shell, channel)
    native = Tray()
    native.tray_shown = tray_shown
    task = asyncio.ensure_future(supervisor._serve(channel, Words(), Running(), native, window,
                                                   release_allowed=release_allowed, park=park))
    return window, native, task


def _ops(channel, name):
    return [op for op, _fields in channel.asked if op == name]


def _shown(channel):
    return [entry for entry in channel.order if entry.startswith("window.show")]


@pytest.mark.asyncio
async def test_closing_to_the_tray_ends_its_sign_in_and_hides_it_only_once_its_page_is_on_the_sign_in_page(quick_lock):
    # G9-R-1 B1: the page leaves while the window is still shown (a hidden web view may draw
    # nothing), so whatever shows it again -- the macOS Dock included -- shows the sign-in page.
    channel = LockChannel(arrives=0.1)
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden)
        hides = [entry for entry in channel.order if entry.startswith("window.hide")]
        assert hides == ["window.hide:settled"], channel.order
        first_lock, hide = channel.order.index("lock"), channel.order.index("window.hide:settled")
        assert first_lock < channel.order.index("locked:True") < channel.order.index("locked:False") < hide
        assert window.signed_out is True
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_page_that_does_not_reach_the_sign_in_page_in_time_is_hidden_anyway_and_open_still_waits(quick_lock):
    channel = LockChannel(arrives=None)
    window, native, task = await _locking(channel)
    try:
        started = asyncio.get_running_loop().time()
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden, 3)
        assert asyncio.get_running_loop().time() - started >= supervisor.LOCK_SECONDS
        assert "window.hide:pending" in channel.order and window.signed_out is False
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: native.noticed == ["desktop.error.reopen_failed_title"], 3)
        assert _shown(channel) == [] and window.hidden
        channel.page_arrives()                              # the next Open finds it there
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: _shown(channel) == ["window.show:settled"])
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_with_no_password_closing_hides_at_once_and_opening_is_as_before(quick_lock):
    channel = LockChannel(signed_in=False)               # open mode: nothing to end
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden)
        order = [entry for entry in channel.order if not entry.startswith("window.setMainMenu")]   # macOS's menu
        assert order[:2] == ["lock", "window.hide:settled"]
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: _shown(channel) == ["window.show:settled"])
        assert _ops(channel, "locked") == ["locked"] and native.noticed == []
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_minimizing_and_a_restore_end_no_sign_in(quick_lock):
    channel = LockChannel()
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowMinimize", None))
        await window.events.put(("windowRestore", None))
        await asyncio.sleep(supervisor.SHOW_POLL_SECONDS * 2)
        assert _ops(channel, "lock") == [] and channel.signed_in
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_closing_with_no_tray_is_not_closing_to_the_tray_and_ends_no_sign_in(quick_lock):
    channel = LockChannel()
    window, native, task = await _locking(channel, tray_shown=False)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: "quit_prompt" in [op for op, _ in channel.asked] or window.minimized)
        await asyncio.sleep(0.1)
        assert _ops(channel, "lock") == [] and not window.hidden
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_rapid_close_and_open_cycles_never_show_or_hide_a_signed_in_page(quick_lock):
    channel = LockChannel(arrives=0.05)
    window, native, task = await _locking(channel)
    try:
        for cycle in range(4):
            channel.signed_in = True                     # the person signed in again
            for _ in range(2):
                await window.events.put(("windowClose", None))
                await window.events.put(("trayMenuItemClicked", {"id": "open"}))
            assert await _until(lambda: not window.hidden and window.events.empty()
                                and len(_shown(channel)) == 2 * (cycle + 1), 5), (cycle, channel.order)
        assert all(entry.endswith(":settled") for entry in channel.order if entry.startswith("window."))
        assert len(_ops(channel, "lock")) == 8 and native.noticed == []
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_tray_gone_while_a_locked_window_is_hidden_keeps_it_hidden_until_its_page_is_there(quick_lock):
    channel = LockChannel(arrives=None)
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden, 3)
        await window.events.put(("trayAvailability", {"shown": False}))
        assert await _until(lambda: native.noticed == ["desktop.error.reopen_failed_title"], 3)
        assert _shown(channel) == [] and window.hidden
    finally:
        await _stop(task)


@pytest.fixture
def quick_release(monkeypatch, quick_lock):
    monkeypatch.setattr(supervisor, "RELEASE_AFTER_SECONDS", 0.2)
    monkeypatch.setattr(supervisor, "RELEASE_RETRY_SECONDS", 0.2)
    ended = []

    async def end_shell(shell, owned, processes):
        ended.append(shell.generation)
    monkeypatch.setattr(supervisor, "_end_shell", end_shell)
    return ended


@pytest.mark.asyncio
async def test_linux_releases_a_window_left_on_the_sign_in_page_and_open_brings_a_fresh_page(quick_release):
    # G9-R-1 N1: the 1.0.5 memory release is kept for a closed, signed-out window. Its page has
    # nothing to lose and no signed-in page to ask; nothing is kept for it (no ``released``): the
    # relaunch loads a fresh page, which the server shows only after the password.
    channel = LockChannel()
    window, native, task = await _locking(channel, release_allowed=True)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.released, 3)
        assert quick_release == [1]                                 # its shell ended
        assert _ops(channel, "release_prompt") == [] and _ops(channel, "released") == []
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: not window.released and not window.hidden, 3)
        assert window.spawns == 2 and window.signed_out is False
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_window_whose_page_did_not_reach_the_sign_in_page_is_not_released_unasked(quick_release):
    channel = LockChannel(arrives=None)
    window, native, task = await _locking(channel, release_allowed=True)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden, 3)
        assert await _until(lambda: _ops(channel, "release_prompt"), 3)   # asked, as before 1.0.12
        assert not window.released or _ops(channel, "released")
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_where_the_shell_stays_a_signed_out_window_is_not_released(quick_release):
    # Windows and macOS: the tray is the shell's own, and parking needs a signed-in page to tell;
    # the sign-in page is as light as the parked page.
    channel = LockChannel()
    window, native, task = await _locking(channel, release_allowed=True, park=True)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden and window.signed_out, 3)
        await asyncio.sleep(0.6)
        assert not window.released and quick_release == [] and _ops(channel, "park") == []
    finally:
        await _stop(task)
