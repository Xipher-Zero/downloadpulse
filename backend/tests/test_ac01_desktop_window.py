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
        assert refused.value.errno == errno.EADDRINUSE
        rival.close()
        # The remembered port, still held, is never handed out twice: a second bind gets another.
        other = supervisor.bind_window_socket(port)
        assert other.getsockname()[1] != port
        other.close()
        # Inheritable only once made so, for the backend alone.
        assert not os.get_inheritable(held.fileno())
        assert supervisor.socket_handle(held) == held.fileno() and os.get_inheritable(held.fileno())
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
    credential = desktop_control.redeem_window_ticket("a" * 22)
    assert credential and desktop_control.window_credential_valid(credential)
    assert desktop_control.redeem_window_ticket("a" * 22) is None                 # once only
    assert not desktop_control.window_credential_valid("x" + credential[1:])
    desktop_control.issue_window_ticket("c" * 22)                                 # a new launch
    assert not desktop_control.window_credential_valid(credential)
    now[0] += desktop_control.WINDOW_TICKET_SECONDS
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
    own, other = os.getuid(), os.getuid() + 1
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


def test_on_linux_the_real_table_names_this_account_for_a_real_connection():
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux only")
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
