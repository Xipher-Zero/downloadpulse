"""1.0.12 WS-B (V3): a drop on the desktop window, captured by its shell.

Linux and macOS: the shell is started with Neutralino's native drop capture
(``--window-emit-drop-events``, desktop-drop-capture.patch) and says what was
dropped (``filesDropped``: paths, and http/https links). The supervisor -- the
trusted local process -- judges and reads each path itself (``take_dropped``):
only regular files of the kinds the page submits or reviews, within the
page's own ceilings; the rest refused by name or counted as not added. It
hands the result to the backend (op ``dropped``), which gives it to the
window's own page alone (event ``desktop_drop``); the page takes each file once
(GET /api/desktop/drops/{token}) and submits it as it submits a drop of its
own. Paths never reach a log: only counts.

* the supervisor's half: every kind of entry, the shell's command line, the
  loop's handling and its logs;
* the backend's half, on a real desktop backend started as the supervisor
  starts it: the window's own page alone is handed the drop, takes each file
  once, never through Local Port; nobody to hand it to removes the files.
"""
from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys
from pathlib import Path

import aiohttp
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.ports import free_port  # noqa: E402
from desktop import supervisor  # noqa: E402
from test_v103_desktop_lifecycle import Running, Words, _Stream, _stop, _until  # noqa: E402
from test_v105_desktop_window_release import Channel as LoopChannel, TestWindow, Tray  # noqa: E402
from test_v114_desktop_local_port import _port_backend  # noqa: E402

POSIX = pytest.mark.only_on(sys.platform == "darwin" or sys.platform.startswith("linux"),
                            reason="the drop is captured natively on Linux and macOS only")


def _files(root: Path) -> dict[str, Path]:
    """One of every kind of thing a person can drop, under ``root``."""
    src = root / "src"
    src.mkdir()
    made = {}
    for name, body in (("a.torrent", b"d4:infoe"), ("b.nzb", b"<nzb/>"), ("c.meta4", b"<metalink/>"),
                       ("d.metalink", b"<metalink/>"), ("links.txt", b"https://dp-drop.example/1.bin\n"),
                       ("notes.pdf", b"%PDF-1.4"), ("empty.torrent", b"")):
        (src / name).write_bytes(body)
        made[name] = src / name
    (src / "big.txt").write_bytes(b"x" * (supervisor.DROP_KINDS[".txt"] + 1))     # over the list's ceiling
    made["big.txt"] = src / "big.txt"
    (src / "folder.torrent").mkdir()
    made["folder.torrent"] = src / "folder.torrent"
    os.symlink(made["a.torrent"], src / "linked.torrent")                         # a link to a regular file
    made["linked.torrent"] = src / "linked.torrent"
    os.symlink("/dev/zero", src / "zero.torrent")                                 # a link to a device
    made["zero.torrent"] = src / "zero.torrent"
    os.mkfifo(src / "pipe.torrent")                                               # never blocks the read
    made["pipe.torrent"] = src / "pipe.torrent"
    made["gone.torrent"] = src / "gone.torrent"                                   # never existed
    return made


@POSIX
def test_every_kind_of_dropped_entry_has_its_exact_outcome_and_only_regular_files_are_read(tmp_path):
    made = _files(tmp_path)
    drops = tmp_path / "drops"
    supervisor.clear_drops(drops)
    entries = [str(made[name]) for name in ("a.torrent", "b.nzb", "c.meta4", "d.metalink", "links.txt", "notes.pdf",
                                             "empty.torrent", "big.txt", "folder.torrent", "linked.torrent",
                                             "zero.torrent", "pipe.torrent", "gone.torrent")]
    entries += ["relative/x.torrent", "https://dp-drop.example/page", "HTTP://dp-drop.example/UP",
                "ftp://dp-drop.example/x", "https://dp-drop.example/bad link", 7, None]
    result = supervisor.take_dropped(entries, drops)

    assert [item["name"] for item in result["files"]] == ["a.torrent", "b.nzb", "c.meta4", "d.metalink", "links.txt",
                                                          "linked.torrent"]
    assert result["refused"] == ["notes.pdf", "empty.torrent", "folder.torrent", "zero.torrent", "pipe.torrent"]
    # big.txt (over its ceiling), gone.torrent, the relative path, ftp:// (neither a path nor a web
    # link) and the malformed link: each counted as not added, never dropped silently.
    assert result["failed"] == 5
    assert result["skipped"] == 0
    assert result["links"] == ["https://dp-drop.example/page", "HTTP://dp-drop.example/UP"]
    # Each file read is its bytes exactly, this account's alone, under an opaque token.
    for item in result["files"]:
        spooled = drops / item["token"]
        assert len(item["token"]) == 32 and set(item["token"]) <= set("0123456789abcdef")
        source = made["a.torrent"] if item["name"] == "linked.torrent" else made[item["name"]]
        assert spooled.read_bytes() == source.read_bytes()
        assert stat.S_IMODE(spooled.lstat().st_mode) == 0o600
    assert stat.S_IMODE(drops.stat().st_mode) == 0o700
    assert len(list(drops.iterdir())) == 6             # nothing else was read
    # Past DROP_FILES: the rest is said as skipped, never read.
    many = supervisor.take_dropped([str(made["a.torrent"])] * (supervisor.DROP_FILES + 3), drops)
    assert (len(many["files"]), many["skipped"]) == (supervisor.DROP_FILES, 3)
    # A new run empties the folder.
    supervisor.clear_drops(drops)
    assert list(drops.iterdir()) == []


def test_the_shell_captures_drops_natively_on_linux_and_macos_and_never_on_windows(tmp_path):
    from test_v108_desktop_shell_server import fake_shell_bundle
    fake_shell_bundle(tmp_path)
    for platform, native in (("linux", True), ("darwin", True), ("win32", False)):
        argv = supervisor.shell_argv(supervisor.shell_binary_path(tmp_path, platform), tmp_path, 8123, platform)
        assert ("--window-emit-drop-events=true" in argv) is native, platform
    # The option is the patched shell's (Neutralino 6.10.0 has no such command-line switch).
    patch = (ROOT / "packaging/desktop/neutralino/desktop-drop-capture.patch").read_text(encoding="utf-8")
    assert '{"--window-emit-drop-events", {"/modes/window/emitDropEvents", "bool"}},' in patch
    # macOS: the web view keeps its drag types and is the capture itself.
    assert "unregisterDraggedTypes" not in patch and 'g_uri_peek_scheme(uris[i])' in patch
    for capture in ('objc_allocateClassPair(own, "DPDropCaptureWebView", 0)', "object_setClass(webview, capture)",
                    '"performDragOperation:"', '"draggingEntered:"', '"draggingUpdated:"', '"prepareForDragOperation:"',
                    '"readObjectsForClasses:options:"', "NSPasteboardURLReadingFileURLsOnlyKey", "objc_msgSendSuper"):
        assert capture in patch, capture
    # The page is told the drag's course (its overlay) by fixed scripts only, on both engines.
    for said in ("{phase:'enter',kind:'files'}", "{phase:'enter',kind:'link'}", "{phase:'leave'}", "{phase:'drop'}",
                 '"drag-leave"', '"webkit_web_view_evaluate_javascript"', '"evaluateJavaScript:completionHandler:"'):
        assert said in patch, said


class DropChannel(LoopChannel):
    def __init__(self, delivered):
        super().__init__()
        self.delivered = delivered

    async def ask(self, op, **fields):
        if op == "dropped":
            self.asked.append((op, fields))
            return {"delivered": self.delivered}
        return await super().ask(op, **fields)


@POSIX
@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
async def test_the_loop_hands_a_drop_to_the_page_or_says_nothing_was_added_and_logs_no_path(tmp_path, caplog,
                                                                                          delivered):
    made = _files(tmp_path)
    drops = tmp_path / "drops"
    supervisor.clear_drops(drops)
    channel = DropChannel(delivered)
    window = TestWindow()
    await window.spawn(0)
    native = Tray()
    caplog.set_level(logging.INFO, logger="downloadpulse.desktop.supervisor")
    task = asyncio.ensure_future(supervisor._serve(channel, Words(), Running(), native, window, drops=drops))
    try:
        await window.events.put(("filesDropped", [str(made["a.torrent"]), str(made["notes.pdf"]),
                                                  str(made["gone.torrent"]), "https://dp-drop.example/x"]))
        assert await _until(lambda: [op for op, _ in channel.asked if op == "dropped"])
        assert await _until(lambda: any("a drop on the window" in r.getMessage() for r in caplog.records))
        fields = next(fields for op, fields in channel.asked if op == "dropped")
        assert [item["name"] for item in fields["files"]] == ["a.torrent"]
        assert (fields["refused"], fields["failed"], fields["skipped"], fields["links"]) == (
            ["notes.pdf"], 1, 0, ["https://dp-drop.example/x"])
        if delivered:
            assert native.noticed == [] and len(list(drops.iterdir())) == 1      # the page takes it
        else:
            assert native.noticed == ["drop.nothing_added"] and list(drops.iterdir()) == []
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert str(tmp_path) not in logged and "a.torrent" not in logged and "dp-drop.example" not in logged
    finally:
        await _stop(task)


# ── the backend's half ──────────────────────────────────────────────────────

async def _raw(port: int, path: str) -> tuple[int, bytes]:
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{port}{path}") as reply:
            return reply.status, await reply.read()


@POSIX
@pytest.mark.asyncio
async def test_a_drop_goes_to_the_windows_own_page_alone_which_takes_each_file_once(tmp_path):
    made = _files(tmp_path)
    drops = tmp_path / "drops"
    supervisor.clear_drops(drops)
    local = free_port()
    desktop = await _port_backend(tmp_path / "desktop", local, env={"DOWNLOADPULSE_DESKTOP_DROPS": str(drops)}).start()
    streams = []
    try:
        assert await desktop.ready()
        ask = desktop.channel.ask

        # No page at all: not delivered, and the files are removed at once.
        dropped = supervisor.take_dropped([str(made["a.torrent"])], drops)
        assert (await ask("dropped", **dropped))["delivered"] is False
        assert list(drops.iterdir()) == []

        # A tab through Local Port is never handed a drop; the window's own page is.
        tab = await _Stream().open(local)
        window = await _Stream().open(desktop.port)
        streams += [tab, window]
        dropped = supervisor.take_dropped([str(made["a.torrent"]), str(made["b.nzb"]), str(made["notes.pdf"]),
                                           "https://dp-drop.example/x"], drops)
        answer = await ask("dropped", **dropped)
        assert answer["delivered"] is True
        name, sent = await window.event(10)
        assert name == "desktop_drop" and sent == dropped
        assert await tab.event(1) is None

        first, second = (item["token"] for item in dropped["files"])
        # Never through Local Port; once at the window's own address, then gone.
        assert (await _raw(local, f"/api/desktop/drops/{first}"))[0] == 403
        assert await _raw(desktop.port, f"/api/desktop/drops/{first}") == (200, made["a.torrent"].read_bytes())
        assert await _until(lambda: not (drops / first).exists())
        status, _body = await _raw(desktop.port, f"/api/desktop/drops/{first}")
        assert status == 404
        assert (await _raw(desktop.port, "/api/desktop/drops/" + "0" * 32))[0] == 404
        assert await _raw(desktop.port, f"/api/desktop/drops/{second}") == (200, made["b.nzb"].read_bytes())

        # What the supervisor would never say is refused, and its files removed.
        bad = supervisor.take_dropped([str(made["c.meta4"])], drops)
        bad["files"][0]["name"] = "../escape.meta4"
        assert (await ask("dropped", **bad))["error"] == "refused"
        assert list(drops.iterdir()) == [] or all(path.name != bad["files"][0]["token"] for path in drops.iterdir())
        assert (await ask("dropped", files=[{"token": "../../etc/passwd", "name": "x.torrent"}], refused=[],
                          failed=0, skipped=0, links=[]))["error"] == "refused"
        assert (await ask("dropped", files=[], refused=[], failed=0, skipped=0,
                          links=["javascript:alert(1)"]))["error"] == "refused"
        assert (await ask("dropped", files=[], refused=[], failed=0, skipped=0, links=[], path="/x"))["error"] \
            == "refused"
    finally:
        for stream in streams:
            await stream.close()
        await desktop.stop()


# ── an API token's client is never the window's page ───────────────────────

@pytest.mark.asyncio
async def test_an_api_tokens_client_is_never_handed_a_drop_nor_may_take_its_files(monkeypatch):
    """The window's page holds a session (or none, with no password), never an
    API token: an Integration token's client at the window's own address --
    which may submit transfers -- is neither sent a drop nor given its files."""
    from types import SimpleNamespace

    from api import routes
    from auth.models import AuthMechanism, Principal
    from core.display_errors import DisplayError

    token = Principal(authenticated=True, mechanism=AuthMechanism.API_TOKEN, subject="t", role="integration")
    monkeypatch.setattr(routes, "_require_window", lambda request: None)      # at the window's own address
    with pytest.raises(DisplayError) as refused:
        await routes.desktop_take_drop("0" * 32, SimpleNamespace(state=SimpleNamespace(principal=token)))
    assert (refused.value.status_code, refused.value.code) == (403, "desktop.window_request_only")

    queue = asyncio.Queue()
    monkeypatch.setattr(routes, "_sse_subscribers", {queue: routes._SseSubscriber(token, window=True)})
    monkeypatch.setattr(routes, "_sse_still_authorized", lambda subscriber: True)
    assert await routes._sse_deliver_drop({"files": [], "refused": [], "failed": 0, "skipped": 0, "links": []}) is False
    assert queue.empty()
