"""AUDIT-1.0.16 AC-01 NC-2 on Windows itself (S1-W, 1.0.16 qualification).

A wrapping-key file another program holds open (a scanner, a backup tool) is a
moment's state: TrustBusy ("try again shortly"), never TrustUnavailable (a
connection whose trust is lost). On Windows os.open reports that sharing
violation only as EACCES, with no winerror, so the earlier check (winerror
32/33) never matched outside a fabricated error; the installed 1.0.16
candidate answered TrustUnavailable. ``_open_key`` re-asks CreateFileW, which
names the reason. A real denial (the file's own ACL) stays TrustUnavailable.
"""
from __future__ import annotations

import errno
import os
import subprocess
import sys

import pytest

from auth import browser_trust as trust
from db import database


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "downloadpulse.db")
    return tmp_path


def test_a_bare_eacces_on_windows_is_rediagnosed_and_elsewhere_left_alone(data_root, monkeypatch):
    """The re-diagnosis is Windows-only and keeps what CreateFileW names."""
    path = data_root / trust.WRAP_FILE
    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))
    monkeypatch.setattr(trust.os, "open", refuse)
    for named, expected in ((32, trust.TrustBusy), (33, trust.TrustBusy), (5, trust.TrustUnavailable)):
        with monkeypatch.context() as scoped:
            scoped.setattr(trust, "_windows_open_error", lambda _path, named=named: named)
            scoped.setattr(trust.os, "name", "nt")
            with pytest.raises(PermissionError) as raised:
                trust._open_key(path)
        assert raised.value.winerror == named
        assert isinstance(trust._failure(raised.value), expected)
    # Not Windows: the C library's error, untouched (POSIX EACCES stays lost).
    with monkeypatch.context() as scoped:
        scoped.setattr(trust.os, "name", "posix")
        with pytest.raises(PermissionError) as raised:
            trust._open_key(path)
    assert getattr(raised.value, "winerror", None) is None
    assert isinstance(trust._failure(raised.value), trust.TrustUnavailable)


@pytest.mark.only_on(sys.platform == "win32", reason="Windows sharing and ACL semantics")
def test_a_key_held_open_by_another_handle_is_busy_and_a_denied_one_lost(data_root):
    import _winapi
    key = trust.wrapping_key(create=True)
    path = data_root / trust.WRAP_FILE
    # Held with no sharing, as another process would: busy, never lost; released, the same key.
    held = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        with pytest.raises(trust.TrustBusy):
            trust.wrapping_key(create=False)
    finally:
        _winapi.CloseHandle(held)
    assert trust.wrapping_key(create=False) == key
    # The file's own ACL denying this account its data (RD, so its ACL stays editable): lost (never retried as busy); restored, the same key.
    account = os.environ["USERNAME"]
    subprocess.run(["icacls", str(path), "/deny", f"{account}:(RD)"], check=True, capture_output=True)
    try:
        with pytest.raises(trust.TrustUnavailable):
            trust.wrapping_key(create=False)
    finally:
        subprocess.run(["icacls", str(path), "/remove:d", account], check=True, capture_output=True)
    assert trust.wrapping_key(create=False) == key


def test_a_refused_read_on_an_open_key_is_a_lock_on_windows_and_untouched_elsewhere(data_root, monkeypatch):
    """A byte-range lock refuses the read, not the open; on Windows that EACCES is 33 (busy)."""
    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(trust.os, "read", refuse)
    for name, expected in (("nt", trust.TrustBusy), ("posix", trust.TrustUnavailable)):
        with monkeypatch.context() as scoped:
            scoped.setattr(trust.os, "name", name)
            with pytest.raises(PermissionError) as raised:
                trust._read_key(0)
        assert isinstance(trust._failure(raised.value), expected)


@pytest.mark.only_on(sys.platform == "win32", reason="Windows byte-range locks")
def test_a_key_under_another_handles_byte_range_lock_is_busy(data_root):
    import ctypes
    import ctypes.wintypes as wintypes
    import msvcrt

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]
    key = trust.wrapping_key(create=True)
    path = data_root / trust.WRAP_FILE
    with open(path, "rb") as holder:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(holder.fileno()))
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY over the whole key.
        assert kernel32.LockFileEx(handle, 0x2 | 0x1, 0, 100, 0, ctypes.byref(OVERLAPPED()))
        try:
            with pytest.raises(trust.TrustBusy):
                trust.wrapping_key(create=False)
        finally:
            kernel32.UnlockFileEx(handle, 0, 100, 0, ctypes.byref(OVERLAPPED()))
    assert trust.wrapping_key(create=False) == key
