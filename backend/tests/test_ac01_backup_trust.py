"""AUDIT-1.0.16 AC-01 P1: no browser trust key in any copy of the database.

A backup is written without it (``_sqlite_backup``; also proven on a real
installation by the AC-01 relay proof), and a restored copy -- one taken by a
version that kept trust in backups, or any other -- is scrubbed while still
staged (``_scrub_staged``): the key's bytes are nowhere in the file, free pages
included, and the row itself is kept -- still secured (its epoch), its key gone:
DownloadPulse refuses it everything sensitive until it is secured again (B2).
"""
from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing

from services.backup import _scrub_staged, _sqlite_backup

KEY = secrets.token_bytes(32).hex()            # its text form, as stored


def _database(path, mode: str) -> None:
    with closing(sqlite3.connect(str(path))) as db:
        db.execute(f"PRAGMA journal_mode={mode}")
        db.execute("CREATE TABLE account_tokens (id TEXT PRIMARY KEY, label TEXT, trust_epoch TEXT, trust_key TEXT,"
                   " trust_enrolled_at TEXT)")
        db.executemany("INSERT INTO account_tokens VALUES (?, ?, NULL, NULL, NULL)",
                       [(f"t{index}", "x" * 200) for index in range(200)])
        db.execute("INSERT INTO account_tokens VALUES ('secured', 'Firefox', 'epoch-1', ?, '2026-12-15')", (KEY,))
        db.commit()


def _key_anywhere(path) -> bool:
    return any(KEY.encode() in candidate.read_bytes()
               for candidate in path.parent.glob(path.name + "*"))


def test_a_staged_restore_is_scrubbed_free_pages_and_sidecars_included(tmp_path):
    for mode in ("WAL", "DELETE"):
        staged = tmp_path / f"staged-{mode}.db"
        _database(staged, mode)
        assert _key_anywhere(staged)                                   # the positive control
        _scrub_staged(staged)
        assert not _key_anywhere(staged), mode
        with closing(sqlite3.connect(str(staged))) as db:
            row = db.execute("SELECT label, trust_epoch, trust_key, trust_enrolled_at FROM account_tokens "
                             "WHERE id='secured'").fetchone()
        assert row == ("Firefox", "epoch-1", None, "2026-12-15")       # kept, still secured, key gone


def test_a_backup_never_holds_the_key_and_leaves_no_scratch(tmp_path):
    live = tmp_path / "data" / "downloadpulse.db"
    live.parent.mkdir()
    _database(live, "WAL")
    destination = tmp_path / "backups" / "copy.db"
    destination.parent.mkdir()
    _sqlite_backup(live, destination)
    assert not _key_anywhere(destination)
    assert _key_anywhere(live)                                         # the live database is unchanged
    assert not list(live.parent.glob(".backup-scrub-*"))
    assert (destination.stat().st_mode & 0o777) == 0o600
