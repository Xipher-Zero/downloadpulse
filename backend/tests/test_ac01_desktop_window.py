"""AUDIT-1.0.16 AC-01 P2: the authentic native window.

* The supervisor's window socket is held from before the backend starts to the
  run's end: no other listener can take the window's port meanwhile.
* The shell is given its launch's single-use ticket in the URL fragment only.
* A ticket is redeemed once, within its time, for the window's credential; a
  new launch's ticket ends the old credential.
* Linux: the window-session peer must be this account's process, by the
  kernel's socket table -- another account's row is refused (a controlled
  table, since a second account is not available here), as is an ambiguous
  or missing row.

The supervised backend serving the inherited socket for real is
test_v114_desktop_control's supervised case.
"""
from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND.parent))

from application import desktop_control  # noqa: E402
from application.desktop_listener import peer_owner_uid  # noqa: E402
from desktop import supervisor  # noqa: E402


def test_the_window_socket_is_held_so_no_other_listener_can_take_the_port():
    held = supervisor.bind_window_socket(0)
    port = held.getsockname()[1]
    try:
        assert held.getsockname()[0] == "127.0.0.1"
        rival = socket.socket()
        rival.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError) as refused:
            rival.bind(("127.0.0.1", port))
        # Windows: SO_EXCLUSIVEADDRUSE refuses even SO_REUSEADDR with WSAEACCES (10013).
        assert refused.value.errno == (errno.EACCES if sys.platform == "win32" else errno.EADDRINUSE)
        rival.close()
        # The remembered port, still held, is never handed out twice: a second bind gets another.
        other = supervisor.bind_window_socket(port)
        assert other.getsockname()[1] != port
        other.close()
        # Inheritable only once made so, for the backend alone.
        # (A socket's own get_inheritable: on Windows its fileno is a handle, not a descriptor.)
        assert not held.get_inheritable()
        assert supervisor.socket_handle(held) == held.fileno() and held.get_inheritable()
    finally:
        held.close()


def test_the_shell_gets_its_ticket_in_the_fragment_only(tmp_path):
    from test_v108_desktop_shell_server import fake_shell_bundle
    fake_shell_bundle(tmp_path)
    binary = supervisor.shell_binary_path(tmp_path, "linux")
    argv = supervisor.shell_argv(binary, tmp_path, 8123, "linux", ticket="T" * 22)
    assert f"--url=http://127.0.0.1:8123/#dp-window={'T' * 22}" in argv
    assert sum("T" * 22 in arg for arg in argv) == 1


def test_a_ticket_is_redeemed_once_in_time_and_a_new_launch_ends_the_old_credential(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(desktop_control.time, "monotonic", lambda: now[0])
    desktop_control.issue_window_ticket("a" * 22)
    assert desktop_control.redeem_window_ticket("b" * 22) is None                 # another ticket
    # Asking whether a ticket is the outstanding one never redeems it.
    assert not desktop_control.window_ticket_outstanding("b" * 22)
    assert desktop_control.window_ticket_outstanding("a" * 22)
    assert desktop_control.window_ticket_outstanding("a" * 22)
    credential = desktop_control.redeem_window_ticket("a" * 22)
    assert not desktop_control.window_ticket_outstanding("a" * 22)
    assert credential and desktop_control.window_credential_valid(credential)
    assert desktop_control.redeem_window_ticket("a" * 22) is None                 # once only
    # A credential differing in its first character (never equal to the real one, whatever it begins with).
    altered = ("y" if credential[0] == "x" else "x") + credential[1:]
    assert altered != credential and not desktop_control.window_credential_valid(altered)
    desktop_control.issue_window_ticket("c" * 22)                                 # a new launch
    assert not desktop_control.window_credential_valid(credential)
    now[0] += desktop_control.WINDOW_TICKET_SECONDS
    assert not desktop_control.window_ticket_outstanding("c" * 22)
    assert desktop_control.redeem_window_ticket("c" * 22) is None                 # expired


def _table(tmp_path, rows: list[tuple[str, str, str, int]]) -> str:
    """A /proc/net/tcp in the kernel's own format: local, remote, state, uid."""
    lines = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
    for index, (local, remote, state, uid) in enumerate(rows):
        lines.append(f"   {index}: {local} {remote} {state} 00000000:00000000 00:00000000 00000000  {uid}        0 1 1")
    path = tmp_path / f"tcp-{len(rows)}-{abs(hash(tuple(rows)))}"
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return str(path)


CLIENT, SERVER = ("127.0.0.1", 40000), ("127.0.0.1", 8123)
C, S = "0100007F:9C40", "0100007F:1FBB"            # 127.0.0.1:40000, 127.0.0.1:8123


def test_the_window_peer_is_the_kernels_record_of_the_client_row_and_nothing_else(tmp_path):
    own, other = 1000, 1001
    # Another account's client: its uid, so the caller refuses it.
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(C, S, "01", other), (S, C, "01", own)]),)) == other
    # This account's: matched by the CLIENT row only (the accepted socket's reverse row is ignored).
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(S, C, "01", other), (C, S, "01", own)]),)) == own
    # Not ESTABLISHED, missing, or ambiguous: no answer at all.
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(C, S, "0A", own)]),)) is None
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(S, C, "01", own)]),)) is None
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(C, S, "01", own), (C, S, "01", other)]),)) is None
    # IPv4-mapped IPv6 (tcp6) counts as the same client, and across both tables it must still be one row.
    mapped_c, mapped_s = "0000000000000000FFFF00000100007F:9C40", "0000000000000000FFFF00000100007F:1FBB"
    v6 = _table(tmp_path, [(mapped_c, mapped_s, "01", other)])
    assert peer_owner_uid(CLIENT, SERVER, (v6,)) == other
    assert peer_owner_uid(CLIENT, SERVER, (_table(tmp_path, [(C, S, "01", own)]), v6)) is None


@pytest.mark.only_on(sys.platform.startswith("linux"), reason="Linux's own socket table")
def test_on_linux_the_real_table_names_this_account_for_a_real_connection():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.create_connection(server.getsockname())
    accepted, _ = server.accept()
    try:
        assert peer_owner_uid(client.getsockname(), server.getsockname()) == os.getuid()
    finally:
        for item in (client, accepted, server):
            item.close()


# macOS (release proof S1-M, 2026-12-15): every account can read every other's command
# lines there (/bin/ps is setuid root), so the window's admission checks its peer as on Linux.
class _Listed:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.returncode = stdout, returncode


def _lsof(stdout="", returncode=0, raises=None, calls=None):
    def run(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        if raises is not None:
            raise raises
        return _Listed(stdout, returncode)
    return run


def test_on_macos_the_window_peer_is_this_accounts_own_client_end_and_nothing_else(monkeypatch):
    from application import desktop_listener as dl
    own = dl.darwin_peer_is_own_account
    monkeypatch.setattr(dl.os, "getuid", lambda: 501, raising=False)          # Windows has none
    client, server = ("127.0.0.1", 52299), ("127.0.0.1", 8123)
    mine = "p73156\nf4\nn127.0.0.1:52299->127.0.0.1:8123\n"
    calls: list = []
    assert own(client, server, run=_lsof(mine, calls=calls)) is True
    argv, kwargs = calls[0]
    # This account's processes only (-a ANDs -u with -i), the client's port, established.
    assert argv[:5] == ["/usr/sbin/lsof", "-a", "-u", "501", "-n"]
    assert "-iTCP@127.0.0.1:52299" in argv and "-sTCP:ESTABLISHED" in argv
    assert kwargs["timeout"] and kwargs["check"] is False
    # Only this server's own accepted socket (the reverse), another server, or nothing listed: refused.
    assert own(client, server, run=_lsof("p1\nf5\nn127.0.0.1:8123->127.0.0.1:52299\n")) is False
    assert own(client, server, run=_lsof("p1\nf4\nn127.0.0.1:52299->127.0.0.1:9999\n")) is False
    assert own(client, server, run=_lsof("", returncode=1)) is False
    assert own(client, server, run=_lsof(mine, returncode=1)) is False
    # lsof missing or slow: refused, never assumed.
    assert own(client, server, run=_lsof(raises=FileNotFoundError())) is False
    assert own(client, server, run=_lsof(raises=subprocess.TimeoutExpired("lsof", 5))) is False
    # Never anything but an IPv4 address on its command line.
    calls.clear()
    assert own(("-h", 1), server, run=_lsof(mine, calls=calls)) is False
    assert own(("::1", 52299), server, run=_lsof(mine, calls=calls)) is False
    assert calls == []


def test_the_window_admission_checks_its_peer_on_linux_and_macos_and_not_on_windows(monkeypatch):
    from application import desktop_listener as dl

    class Request:
        client = ("127.0.0.1", 52299)
        scope = {"server": ("127.0.0.1", 8123)}

    asked: list = []
    monkeypatch.setattr(dl, "darwin_peer_is_own_account", lambda c, s: asked.append(("darwin", c, s)) or False)
    monkeypatch.setattr(dl, "peer_owner_uid", lambda c, s: asked.append(("linux", c, s)) or None)
    monkeypatch.setattr(dl.os, "getuid", lambda: 501, raising=False)          # Windows has none
    monkeypatch.setattr(dl.sys, "platform", "darwin")
    assert dl.window_peer_is_own_account(Request()) is False
    monkeypatch.setattr(dl.sys, "platform", "linux")
    assert dl.window_peer_is_own_account(Request()) is False
    assert [kind for kind, *_ in asked] == ["darwin", "linux"]
    monkeypatch.setattr(dl.sys, "platform", "win32")
    assert dl.window_peer_is_own_account(Request()) is True
    assert len(asked) == 2


@pytest.mark.only_on(sys.platform == "darwin", reason="macOS's own lsof")
def test_on_macos_the_real_lsof_names_this_accounts_client_end_of_a_real_connection():
    from application.desktop_listener import darwin_peer_is_own_account as own
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.create_connection(server.getsockname())
    accepted, _ = server.accept()
    try:
        assert own(client.getsockname(), server.getsockname()) is True
        # The same client end named against another server: no such connection.
        assert own(client.getsockname(), ("127.0.0.1", server.getsockname()[1] ^ 1)) is False
    finally:
        for item in (client, accepted, server):
            item.close()


def test_the_route_asks_the_peers_account_only_for_the_holder_of_the_ticket_off_the_event_loop():
    """macOS's peer check runs lsof (review of the S1-M corrective): any local caller can name
    the window's port, so only the outstanding ticket's holder may make the backend run it."""
    source = (BACKEND / "api" / "routes.py").read_text(encoding="utf-8")
    route = source[source.index("async def desktop_window_session("):]
    route = route[:route.index("\n@router.")]
    order = [route.index(name) for name in ("window_session_headers(request)", "window_ticket_outstanding(body.ticket)",
                                             "await asyncio.to_thread(window_peer_is_own_account, request)",
                                             "redeem_window_ticket(body.ticket) if admitted")]
    assert order == sorted(order)
    assert "window_session_request(" not in route
