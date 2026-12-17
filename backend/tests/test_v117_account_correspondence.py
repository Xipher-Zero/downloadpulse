"""AUDIT-1.0.17 R2-1 (operator Gate 2 option A): account correspondence.

Each account row holds its own opaque correspondence: 128 cryptographically
random bits, made when the row is created (``auth.accounts._new_correspondence``)
or, for a row from before it existed, once by ``_initialize_correspondence``.
It survives renames, credential changes and token renewal; a new row -- a
deleted account created again, or another installation's default Admin -- has a
new one; the database refuses to change or duplicate one. It is handed only to
the account's own browser session (``tests/test_browser_pairing.py``,
``tests/test_browser_jobs.py``), and no route takes it as input.

Disposable databases under ``tmp_path`` only; synthetic accounts and throwaway
passwords.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import db.database as database
from auth import accounts

pytestmark = pytest.mark.asyncio

VALUE = re.compile(r"[A-Za-z0-9_-]{22}")          # token_urlsafe(16): 128 bits


async def installation(path: Path, monkeypatch) -> None:
    monkeypatch.setattr(database, "DB_PATH", path)
    await database.init_db()


def rows(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as conn:
        return dict(conn.execute("SELECT id, correspondence FROM accounts").fetchall())


async def test_every_account_has_its_own_random_value_whatever_its_name(tmp_path, monkeypatch):
    await installation(tmp_path / "one.db", monkeypatch)
    first = await accounts.create_local_account("pat1", "throwaway-1", role="user", display_name="Pat")
    second = await accounts.create_local_account("pat2", "throwaway-2", role="user", display_name="Pat")
    integration = await accounts.create_integration_account("Pat")
    values = rows(tmp_path / "one.db")
    assert set(values) >= {accounts.DEFAULT_ADMIN_ID, accounts.DEFAULT_INTEGRATION_ID,
                           first.id, second.id, integration.id}
    assert all(VALUE.fullmatch(value) for value in values.values())
    assert len(set(values.values())) == len(values)               # same display name, different accounts


async def test_renames_credential_changes_and_tokens_keep_it(tmp_path, monkeypatch):
    await installation(tmp_path / "one.db", monkeypatch)
    pat = await accounts.create_local_account("pat", "throwaway-1", role="user", display_name="Pat")
    before = await accounts.account_correspondence(pat.id)
    await accounts.set_display_name(pat.id, "Patricia")
    await accounts.set_username(accounts.DEFAULT_ADMIN_ID, pat.id, "patricia")
    await accounts.reset_password(accounts.DEFAULT_ADMIN_ID, pat.id, "throwaway-2")
    await accounts.issue_browser_token(pat.id, "Firefox")
    await accounts.issue_browser_token(pat.id, "Firefox again")
    assert await accounts.account_correspondence(pat.id) == before
    await database.init_db()                                       # a restart: the schema pass again
    assert await accounts.account_correspondence(pat.id) == before


async def test_a_deleted_account_created_again_gets_a_new_value(tmp_path, monkeypatch):
    await installation(tmp_path / "one.db", monkeypatch)
    pat = await accounts.create_local_account("pat", "throwaway-1", role="user", display_name="Pat")
    old = await accounts.account_correspondence(pat.id)
    await accounts.delete_account(accounts.DEFAULT_ADMIN_ID, pat.id)
    again = await accounts.create_local_account("pat", "throwaway-1", role="user", display_name="Pat")
    assert again.id != pat.id and await accounts.account_correspondence(again.id) not in {"", old}
    assert await accounts.account_correspondence(pat.id) == old    # the tombstone keeps its own


async def test_two_installations_default_admins_never_share_it(tmp_path, monkeypatch):
    await installation(tmp_path / "one.db", monkeypatch)
    one = await accounts.account_correspondence(accounts.DEFAULT_ADMIN_ID)
    await installation(tmp_path / "two.db", monkeypatch)          # initialized independently (or again)
    two = await accounts.account_correspondence(accounts.DEFAULT_ADMIN_ID)
    assert VALUE.fullmatch(one) and VALUE.fullmatch(two) and one != two


async def test_the_database_refuses_to_change_or_duplicate_it(tmp_path, monkeypatch):
    path = tmp_path / "one.db"
    await installation(path, monkeypatch)
    pat = await accounts.create_local_account("pat", "throwaway-1", role="user")
    admin = rows(path)[accounts.DEFAULT_ADMIN_ID]
    with closing(sqlite3.connect(path)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="account correspondence is fixed"):
            conn.execute("UPDATE accounts SET correspondence='replaced-value-00000000' WHERE id=?", (pat.id,))
        with pytest.raises(sqlite3.IntegrityError, match="account correspondence is fixed"):
            conn.execute("UPDATE accounts SET correspondence=NULL WHERE id=?", (pat.id,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO accounts(id,role,origin,display_name,correspondence,created_at,updated_at) "
                         "VALUES('x','user','local','X',?,'t','t')", (admin,))
        conn.execute("UPDATE accounts SET display_name='Other' WHERE id=?", (pat.id,))    # other columns: as ever
        conn.commit()


async def test_a_row_from_before_it_existed_gets_one_value_once(tmp_path, monkeypatch):
    """The upgrade backfill: a NULL row (as a pre-1.0.17 database holds every row) gets
    its own new value at the schema pass, and keeps it at the next one."""
    path = tmp_path / "one.db"
    await installation(path, monkeypatch)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER accounts_correspondence_fixed")
        conn.execute("UPDATE accounts SET correspondence=NULL")
        conn.commit()
    await database.init_db()
    first = rows(path)
    assert all(VALUE.fullmatch(value) for value in first.values()) and len(set(first.values())) == len(first)
    await database.init_db()
    assert rows(path) == first


def test_nothing_but_the_session_answer_reads_or_takes_it():
    """Not a credential: the value leaves core only in the browser session answer, and no
    route, request model or authentication path takes it as input."""
    backend = Path(__file__).resolve().parents[1]
    # Every boundary that authenticates, authorizes or answers a client ("correspondence" is
    # also an older, unrelated word of the transfer core, which never touches accounts).
    boundary = [path for folder in ("api", "auth", "external", "application", "core", "services")
                for path in (backend / folder).rglob("*.py")]
    readers = sorted(str(path.relative_to(backend)) for path in boundary
                     if "correspondence" in path.read_text(encoding="utf-8"))
    assert readers == ["api/browser_routes.py", "auth/accounts.py", "services/backup.py"]
    assert not any("accounts.correspondence" in path.read_text(encoding="utf-8")
                   or "account_correspondence" in path.read_text(encoding="utf-8")
                   for path in backend.rglob("*.py")
                   if "tests" not in path.parts and path.parent.name not in {"api", "auth", "services"})
    routes = (backend / "api" / "browser_routes.py").read_text(encoding="utf-8")
    assert routes.count("account_correspondence(") == 1
    assert "account_correspondence(principal.account_id)" in routes


def test_every_account_insert_names_its_correspondence():
    """Each place an account row is created makes its value in the same statement: a row
    never answers a browser without one (until the next schema pass would fill it)."""
    backend = Path(__file__).resolve().parents[1]
    inserts = []
    for path in backend.rglob("*.py"):
        if "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for found in re.finditer(r"INSERT(?:\s+OR\s+\w+)?\s+INTO\s+accounts\s*\(([^)]*)\)", text, re.IGNORECASE):
            inserts.append((str(path.relative_to(backend)), found.group(1)))
    assert len(inserts) == 6, inserts
    assert all("correspondence" in columns for _path, columns in inserts), inserts
    assert not re.search(r"REPLACE\s+INTO\s+accounts", "\n".join(
        path.read_text(encoding="utf-8") for path in backend.rglob("*.py") if "tests" not in path.parts), re.IGNORECASE)
