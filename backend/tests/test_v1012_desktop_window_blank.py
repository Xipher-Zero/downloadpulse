"""1.0.12 V2: the desktop window closes to the tray showing nothing -- no
content, no sign-in form -- yet keeps the MAC-04 protection (G9-R-1 B1).

* The supervisor has the backend tell the window's own page (op ``blank``)
  to cover itself with a blank in its theme's background; once the page says
  it is drawn (op ``blanked``) the window is hidden, and only then, hidden, is
  its sign-in ended (op ``lock``) and its page gated (op ``locked``) as
  before. No page told, or none answering within BLANK_SECONDS: the MAC-04
  order (lock, the page on the sign-in page while shown, then hide), logged.
  Open mode is unchanged.
* Only the window's own page, signed in with a window session, is told: never
  a browser through Local Port, nor a browser's session presented at the
  window's address. Its acknowledgement (POST /desktop/blanked) needs the
  blank's single-use nonce and the window's address, and blanks nothing; no
  route can tell a page to blank.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(ROOT))

from application import desktop_control  # noqa: E402
from core.ports import free_port  # noqa: E402
from desktop import supervisor  # noqa: E402
from test_browser_pairing import Person  # noqa: E402
from test_v1012_desktop_window_lock import LockChannel, _locking, _ops, _shown, quick_lock  # noqa: E402,F401
from test_v103_desktop_lifecycle import _stop, _until  # noqa: E402
from test_v114_desktop_control import PASSWORD, Backend  # noqa: E402


# ── the control channel, alone ──────────────────────────────────────────────

@pytest.fixture
def blanking(monkeypatch):
    told = []

    async def blank_window(nonce):
        told.append(nonce)
        return True
    monkeypatch.setattr(desktop_control, "_blank_nonce", None)
    monkeypatch.setattr(desktop_control, "_blank_acknowledged", False)
    monkeypatch.setitem(desktop_control._edge, "blank_window", blank_window)
    return told


@pytest.mark.asyncio
async def test_a_blank_is_acknowledged_once_with_its_own_nonce_and_a_new_blank_starts_over(blanking, monkeypatch):
    answer = desktop_control.answer
    assert await answer(None, {"id": 1, "op": "blanked"}) == {"id": 1, "blanked": False}
    assert await answer(None, {"id": 2, "op": "blank"}) == {"id": 2, "told": True}
    nonce = blanking[-1]
    assert desktop_control.acknowledge_blank("not-" + nonce) is False
    assert desktop_control.acknowledge_blank(None) is False
    assert (await answer(None, {"id": 3, "op": "blanked"}))["blanked"] is False
    assert desktop_control.acknowledge_blank(nonce) is True
    assert desktop_control.acknowledge_blank(nonce) is False                 # single use
    assert (await answer(None, {"id": 4, "op": "blanked"}))["blanked"] is True
    # The next close: a fresh nonce, nothing acknowledged yet, the old nonce worth nothing.
    assert (await answer(None, {"id": 5, "op": "blank"}))["told"] is True
    assert blanking[-1] != nonce and (await answer(None, {"id": 6, "op": "blanked"}))["blanked"] is False
    assert desktop_control.acknowledge_blank(nonce) is False
    # Extra fields are refused and change nothing.
    assert await answer(None, {"id": 7, "op": "blank", "page": "any"}) == {"id": 7, "error": "refused"}
    assert await answer(None, {"id": 8, "op": "blanked", "blanked": True}) == {"id": 8, "error": "refused"}
    # No page to tell: nothing can be acknowledged.
    monkeypatch.setitem(desktop_control._edge, "blank_window", None)
    assert (await answer(None, {"id": 9, "op": "blank"}))["told"] is False
    assert desktop_control.acknowledge_blank(blanking[-1]) is False


def test_nothing_but_the_control_channel_tells_a_page_to_blank():
    # The event is made in one place, bound into the channel alone; no route reaches it.
    callers = sorted(path.relative_to(BACKEND).as_posix() for path in BACKEND.rglob("*.py")
                     if "tests" not in path.parts and re.search(r"_sse_blank_window\b(?!``)",
                                                                path.read_text(encoding="utf-8")))
    assert callers == ["api/routes.py"], callers
    routes = (BACKEND / "api" / "routes.py").read_text(encoding="utf-8")
    assert routes.count("_sse_blank_window(") == 1                           # its definition
    assert routes.count("blank_window=_sse_blank_window") == 1               # bound into the channel alone
    assert routes.count('"desktop_blank"') == 1
    control = (BACKEND / "application" / "desktop_control.py").read_text(encoding="utf-8")
    assert control.count('_edge["blank_window"](') == 1 and 'if op == "blank":' in control
    from api.routes import router
    blanked = [route for route in router.routes if "blank" in getattr(route, "path", "")]
    assert [(route.path, sorted(route.methods)) for route in blanked] == [("/desktop/blanked", ["POST"])]


# ── a real desktop backend ──────────────────────────────────────────────────

async def _stream(http: aiohttp.ClientSession, url: str, seen: list, ready: asyncio.Event):
    """Read a live event stream, recording each event and its data."""
    async with http.get(url, headers={"Accept": "text/event-stream"}) as reply:
        assert reply.status == 200
        ready.set()
        event = None
        async for raw in reply.content:
            line = raw.decode().strip()
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event not in {None, "ping", "connected", "stats_changed"}:
                seen.append((event, line[6:]))


@pytest.mark.asyncio
async def test_only_the_windows_own_signed_in_page_is_blanked_and_only_it_can_say_so(tmp_path):
    local_port = free_port()
    backend = Backend(tmp_path, config_extra={"desktop_local_port": local_port})
    backend.env = {**backend.env, "DOWNLOADPULSE_DESKTOP_PORT": str(backend.port)}
    await backend.start()
    people, streams = [], []
    try:
        assert await backend.ready()
        window_address = SimpleNamespace(base=f"http://127.0.0.1:{backend.port}")
        local_address = SimpleNamespace(base=f"http://127.0.0.1:{local_port}")
        window = await Person.sign_in(window_address, "owner", PASSWORD)
        browser = await Person.sign_in(local_address, "owner", PASSWORD)       # the same person, a browser tab
        people += [window, browser]
        seen = {"window": [], "browser": [], "browser_at_window": []}
        ready = {name: asyncio.Event() for name in seen}
        # The browser's own Local Port session presented at the window's address (cookies on
        # 127.0.0.1 are shared across ports within one browser): a window connection, not a
        # window session.
        for name, http, url in (("window", window.http, window_address.base),
                                ("browser", browser.http, local_address.base),
                                ("browser_at_window", browser.http, window_address.base)):
            streams.append(asyncio.ensure_future(_stream(http, url + "/api/events/stream", seen[name], ready[name])))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready.values())), 10)
        await asyncio.sleep(0.3)
        ask = backend.channel.ask

        assert (await ask("blank"))["told"] is True
        assert await _until(lambda: seen["window"], 5)
        await asyncio.sleep(0.3)
        assert [event for event, _ in seen["window"]] == ["desktop_blank"]
        assert seen["browser"] == [] and seen["browser_at_window"] == [], seen
        nonce = re.search(r'"nonce": ?"([^"]+)"', seen["window"][0][1]).group(1)

        # Only the window's address, only with that nonce, only once -- and saying so blanks nothing.
        assert (await browser.call("POST", "/api/desktop/blanked", json={"nonce": nonce}))[0] == 403
        assert (await window.call("POST", "/api/desktop/blanked", json={"nonce": nonce[:-1]}))[0] == 409
        assert (await ask("blanked"))["blanked"] is False
        assert (await window.call("POST", "/api/desktop/blanked", json={"nonce": nonce, "x": 1}))[0] == 422
        assert (await window.call("POST", "/api/desktop/blanked", json={"nonce": nonce})) == (
            200, {"acknowledged": True})
        assert (await ask("blanked"))["blanked"] is True
        assert (await window.call("POST", "/api/desktop/blanked", json={"nonce": nonce}))[0] == 409
        # No route makes a page blank: there is none to ask.
        for method, path in (("POST", "/api/desktop/blank"), ("GET", "/api/desktop/blank"),
                             ("PUT", "/api/desktop/blanked")):
            assert (await window.call(method, path, json={}))[0] in {404, 405}
        assert [event for event, _ in seen["window"]] == ["desktop_blank"] and seen["browser"] == []

        # Then, hidden, the lock: the window's session ends, the browser's does not.
        assert (await ask("lock"))["ended"] == 1
        assert (await browser.call("GET", "/api/auth/session"))[0] == 200
        # With no window session left there is no page to blank (the sign-in page, open mode).
        assert (await ask("blank"))["told"] is False
        await asyncio.sleep(0.3)
        assert seen["browser"] == [] and seen["browser_at_window"] == []
    finally:
        for stream in streams:
            stream.cancel()
        await asyncio.gather(*streams, return_exceptions=True)
        for person in people:
            await person.close()
        await backend.stop()


# ── the supervisor's half ───────────────────────────────────────────────────

class BlankChannel(LockChannel):
    """The lock's channel with a page that blanks itself: ``blank`` tells it
    (when ``page`` -- a signed-in window page -- is there) and it says so
    ``acknowledges`` seconds later (None: never). ``order`` records blank and
    blanked answers with the lock's entries and the shell's calls."""

    def __init__(self, *, page=True, acknowledges=0.05, **kwargs):
        super().__init__(**kwargs)
        self.page, self.acknowledges, self.drawn = page, acknowledges, False

    def draw(self):
        self.drawn = True

    async def ask(self, op, **fields):
        if op == "blank":
            self.asked.append((op, fields))
            self.order.append("blank")
            told = self.page and self.signed_in
            self.drawn = False
            if told and self.acknowledges is not None:
                asyncio.get_running_loop().call_later(self.acknowledges, self.draw)
            return {"told": told}
        if op == "blanked":
            self.asked.append((op, fields))
            self.order.append(f"blanked:{self.drawn}")
            return {"blanked": self.drawn}
        return await super().ask(op, **fields)


@pytest.fixture
def quick_blank(quick_lock, monkeypatch):
    monkeypatch.setattr(supervisor, "BLANK_SECONDS", 0.4)
    monkeypatch.setattr(supervisor, "BLANK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(supervisor, "BLANK_MARGIN_SECONDS", 0.01)





def _order(channel):
    """The close's own order: macOS's main menu, set as the loop starts, is not part of it."""
    return [entry for entry in channel.order if not entry.startswith("window.setMainMenu")]


def _calls(channel):
    return [entry for entry in _order(channel) if entry.startswith(("window.", "blank", "lock"))]


@pytest.mark.asyncio
async def test_closing_to_the_tray_blanks_the_page_hides_it_then_locks_it_hidden_and_open_still_waits(quick_blank):
    channel = BlankChannel(acknowledges=0.05, arrives=0.1)
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden and window.signed_out, 3)
        order = _order(channel)
        hide = order.index("window.hide:settled")
        # blank -> not yet drawn -> drawn -> hide -> lock -> pending -> on the sign-in page.
        assert order[0] == "blank" and "blanked:False" in order[:hide]
        assert order[hide - 1] == "blanked:True" and order.count("blanked:True") == 1
        assert order[hide + 1] == "lock"
        assert order.index("locked:True") > hide and order.index("locked:False") > order.index("locked:True")
        assert [entry for entry in order if entry.startswith("window.hide")] == ["window.hide:settled"]
        # Reopened: Open still asks whether the page is on the sign-in page first.
        locked_before = len(_ops(channel, "locked"))
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: _shown(channel) == ["window.show:settled"])
        assert len(_ops(channel, "locked")) == locked_before + 1 and native.noticed == []
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_blank_locked_window_whose_page_has_not_left_is_not_shown_again(quick_blank):
    channel = BlankChannel(acknowledges=0.02, arrives=None)
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden and "locked:True" in channel.order, 3)
        assert channel.order.index("window.hide:settled") < channel.order.index("lock")
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: native.noticed == ["desktop.error.reopen_failed_title"], 3)
        assert _shown(channel) == [] and window.hidden and window.signed_out is False
        channel.page_arrives()
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: _shown(channel) == ["window.show:settled"], 3)
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_page_that_does_not_say_its_blank_is_drawn_falls_back_to_locking_before_hiding(quick_blank, caplog):
    channel = BlankChannel(acknowledges=None, arrives=0.05)
    window, native, task = await _locking(channel)
    try:
        started = asyncio.get_running_loop().time()
        with caplog.at_level(logging.WARNING, logger=supervisor.logger.name):
            await window.events.put(("windowClose", None))
            assert await _until(lambda: window.hidden, 3)
        assert asyncio.get_running_loop().time() - started >= supervisor.BLANK_SECONDS
        order = _calls(channel)
        assert order[0] == "blank" and set(order[1:order.index("lock")]) == {"blanked:False"}
        # The MAC-04 order: lock, the page on the sign-in page while shown, then hide.
        assert channel.order.index("lock") < channel.order.index("locked:False") < channel.order.index(
            "window.hide:settled")
        assert window.signed_out is True
        assert any("did not say its blank was drawn" in record.getMessage() for record in caplog.records)
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_with_no_password_closing_tells_no_page_and_is_as_before(quick_blank):
    channel = BlankChannel(signed_in=False)              # open mode: no window session, no page told
    window, native, task = await _locking(channel)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: window.hidden)
        assert _calls(channel) == ["blank", "lock", "window.hide:settled"]
        await window.events.put(("trayMenuItemClicked", {"id": "open"}))
        assert await _until(lambda: _shown(channel) == ["window.show:settled"])
        assert native.noticed == []
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_closing_with_no_tray_blanks_nothing(quick_blank):
    channel = BlankChannel()
    window, native, task = await _locking(channel, tray_shown=False)
    try:
        await window.events.put(("windowClose", None))
        assert await _until(lambda: "quit_prompt" in [op for op, _ in channel.asked] or window.minimized)
        await asyncio.sleep(0.1)
        assert _ops(channel, "blank") == [] and _ops(channel, "lock") == [] and not window.hidden
    finally:
        await _stop(task)
