"""AUDIT-1.0.16 AC-01 B2 (operator option A): trust keys at rest, wrapped.

A connection's trust key is stored only encrypted under one installation
wrapping key, in its own owner-only file beside the database, bound to the
connection and its epoch (``auth.browser_trust.wrap_trust``). Every way the
key cannot be recovered -- the file missing, corrupt, loosened, a link,
another installation's, or the stored value for another connection or epoch --
is ``TrustUnavailable``, never a usable key and never "unsecured". The file is
made exclusively and atomically: concurrent first enrollments agree on one key,
and a file that exists is never replaced. (The rollback exposure itself --
v1.0.15's own backup run on this version's data -- is proven by the relay
proof, qualification/relay.)
"""
from __future__ import annotations

import errno
import os
import secrets
import threading

import pytest

from auth import browser_trust as trust
from db import database


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "downloadpulse.db")
    return tmp_path


ROOT = secrets.token_bytes(32)


def test_wrapped_round_trip_and_the_file_is_private(data_root):
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    assert stored.startswith("w1.") and ROOT.hex() not in stored and trust.b64(ROOT) not in stored
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT
    path = data_root / trust.WRAP_FILE
    assert (path.stat().st_mode & 0o777) == 0o600
    assert path.stat().st_size == len(b"DPTWK1\n") + 32
    assert not list(data_root.glob(".browser-trust.key.*"))           # no scratch left


def test_bound_to_its_connection_and_epoch(data_root):
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    for token_id, epoch in (("token-b", "epoch-1"), ("token-a", "epoch-2")):
        with pytest.raises(trust.TrustUnavailable):
            trust.unwrap_trust(token_id, epoch, stored)


# A fixed id for the raw key: ROOT is random per process, and a case id must be the same in
# every process (the inventory collects in one, a shard runs in another).
@pytest.mark.parametrize("stored", [None, "", pytest.param(trust.b64(ROOT), id="raw-key"), "w1.", "w1.a.b.c", "w1.!!!.???"])
def test_nothing_unwrapped_is_ever_a_key(data_root, stored):
    trust.wrap_trust("token-a", "epoch-1", ROOT)
    with pytest.raises(trust.TrustUnavailable):
        trust.unwrap_trust("token-a", "epoch-1", stored)


def _faults(path):
    good = path.read_bytes()

    def missing():
        path.unlink()

    def corrupt():
        path.write_bytes(good[:20])

    def incorrect():                                   # another installation's key, private and well formed
        path.write_bytes(b"DPTWK1\n" + secrets.token_bytes(32))

    def loosened():
        os.chmod(path, 0o644)

    def linked():
        elsewhere = path.with_name("elsewhere.key")
        elsewhere.write_bytes(good)
        os.chmod(elsewhere, 0o600)
        path.unlink()
        os.symlink(elsewhere, path)

    def restore():
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_bytes(good)
        os.chmod(path, 0o600)

    return {"missing": missing, "corrupt": corrupt, "incorrect": incorrect, "loosened": loosened,
            "linked": linked}, restore


@pytest.mark.parametrize("fault", ["missing", "corrupt", "incorrect", "loosened", "linked"])
def test_every_unrecoverable_key_fails_closed_and_recovers_with_the_file(data_root, fault):
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    path = data_root / trust.WRAP_FILE
    faults, restore = _faults(path)
    faults[fault]()
    with pytest.raises(trust.TrustUnavailable):
        trust.unwrap_trust("token-a", "epoch-1", stored)
    restore()
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT    # the control: the same file, recovered


@pytest.mark.parametrize("fault", ["corrupt", "loosened", "linked"])
def test_a_key_file_that_exists_is_never_replaced(data_root, fault):
    trust.wrap_trust("token-a", "epoch-1", ROOT)
    path = data_root / trust.WRAP_FILE
    faults, _restore = _faults(path)
    faults[fault]()
    before = os.readlink(path) if path.is_symlink() else path.read_bytes()
    with pytest.raises(trust.TrustUnavailable):
        trust.wrap_trust("token-b", "epoch-1", ROOT)                   # a new enrollment is refused
    assert (os.readlink(path) if path.is_symlink() else path.read_bytes()) == before


def test_concurrent_first_enrollments_agree_on_one_key(data_root):
    barrier, stored, errors = threading.Barrier(12), {}, []

    def enroll(index):
        try:
            barrier.wait()
            stored[index] = trust.wrap_trust(f"token-{index}", "epoch-1", ROOT)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=enroll, args=(index,)) for index in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert all(trust.unwrap_trust(f"token-{index}", "epoch-1", value) == ROOT for index, value in stored.items())
    assert sorted(p.name for p in data_root.iterdir()) == [trust.WRAP_FILE]


def test_the_file_is_never_a_name_any_backup_copies():
    # v1.0.15's backup (and this version's) copies the database, config.json and avatar.<ext> by name.
    assert trust.WRAP_FILE not in {"config.json", "downloadpulse.db"} and not trust.WRAP_FILE.startswith("avatar.")


@pytest.mark.parametrize("code", [errno.EMFILE, errno.ENFILE, errno.EIO, errno.EINTR])
def test_a_transient_read_failure_is_busy_never_lost(data_root, monkeypatch, code):
    """G9 corrective review F-3: a moment's failure says nothing about the key file, so it is
    TrustBusy (503, try again) -- never TrustUnavailable, which the identity route answers with
    the older proof as a connection whose trust is lost."""
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    real = os.open

    def failing(path, *args, **kwargs):
        if str(path).endswith(trust.WRAP_FILE):
            raise OSError(code, os.strerror(code))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing)
    with pytest.raises(trust.TrustBusy):
        trust.unwrap_trust("token-a", "epoch-1", stored)
    with pytest.raises(trust.TrustBusy):
        trust.wrap_trust("token-b", "epoch-1", ROOT)
    monkeypatch.setattr(os, "open", real)
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT    # the control


def test_a_scratch_copy_left_behind_is_discarded_once_stale(data_root):
    """G9 corrective review F-2: a crash between link and unlink leaves no lasting second copy."""
    trust.wrap_trust("token-a", "epoch-1", ROOT)
    stale = data_root / f".{trust.WRAP_FILE}.leftover"
    fresh = data_root / f".{trust.WRAP_FILE}.underway"
    stale.write_bytes(b"x")
    fresh.write_bytes(b"x")
    os.utime(stale, (1, 1))
    (data_root / trust.WRAP_FILE).unlink()
    trust.wrap_trust("token-b", "epoch-1", ROOT)                        # makes a new key, then tidies
    assert not stale.exists() and fresh.exists()


def test_a_leftover_beside_an_existing_key_is_discarded_on_the_first_read(data_root, monkeypatch):
    """NC-1: the leftover a crash between link and unlink leaves sits beside a key that exists;
    the first read of that key in a process removes it (once a minute old)."""
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    stale = data_root / f".{trust.WRAP_FILE}.crashed"
    stale.write_bytes(b"x")
    os.utime(stale, (1, 1))
    monkeypatch.setattr(trust, "_swept", set())                        # a new process
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT
    assert not stale.exists() and (data_root / trust.WRAP_FILE).exists()


def test_a_windows_sharing_violation_is_busy(data_root, monkeypatch):
    """NC-2: EACCES with winerror 32 (sharing violation) is a moment's state: busy, not lost."""
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    real = os.open

    def sharing(path, *args, **kwargs):
        if str(path).endswith(trust.WRAP_FILE):
            error = PermissionError(errno.EACCES, "sharing violation")
            error.winerror = 32
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", sharing)
    with pytest.raises(trust.TrustBusy):
        trust.unwrap_trust("token-a", "epoch-1", stored)


@pytest.mark.parametrize("winerror, expected", [
    (None, trust.TrustUnavailable),     # POSIX EACCES: CPython sets no winerror there
    (5, trust.TrustUnavailable),        # ERROR_ACCESS_DENIED: a wrong ACL is the file's state, not a moment's
    (32, trust.TrustBusy),              # ERROR_SHARING_VIOLATION (the NC-2 positive, beside its controls)
    (33, trust.TrustBusy),              # ERROR_LOCK_VIOLATION
])
def test_only_a_sharing_or_lock_violation_makes_eacces_busy(data_root, monkeypatch, winerror, expected):
    """Final NC-1/NC-2 verification V-2: the negative control. Plain EACCES, and EACCES with
    winerror 5, stay TrustUnavailable (lost, never retried as busy); only winerror 32/33 is busy."""
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    real = os.open

    def denied(path, *args, **kwargs):
        if str(path).endswith(trust.WRAP_FILE):
            error = PermissionError(errno.EACCES, "access denied")
            if winerror is not None:
                error.winerror = winerror
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(expected) as raised:
        trust.unwrap_trust("token-a", "epoch-1", stored)
    assert type(raised.value) is expected                                # never the other class
    monkeypatch.setattr(os, "open", real)
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT    # the control: the file itself is fine


def test_a_hard_linked_leftover_of_the_key_itself_is_unlinked_and_the_key_kept(data_root, monkeypatch):
    """Final NC-1/NC-2 verification V-3: the realistic NC-1 leftover -- a crash between the link and
    the unlink leaves the scratch name as a second hard link to the key's own inode, both over a minute
    old. The first read in a new process removes that name only; the key's name and content stay."""
    stored = trust.wrap_trust("token-a", "epoch-1", ROOT)
    key = data_root / trust.WRAP_FILE
    before = key.read_bytes()
    leftover = data_root / f".{trust.WRAP_FILE}.crashed"
    os.link(key, leftover)
    assert os.path.samefile(key, leftover) and key.stat().st_nlink == 2
    os.utime(leftover, (1, 1))                                          # one inode: the key is that old too
    assert key.stat().st_mtime == 1
    monkeypatch.setattr(trust, "_swept", set())                        # a new process
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT
    assert not leftover.exists()
    assert key.exists() and key.stat().st_nlink == 1 and key.read_bytes() == before
    assert (key.stat().st_mode & 0o777) == 0o600
    assert trust.unwrap_trust("token-a", "epoch-1", stored) == ROOT    # still this installation's key
