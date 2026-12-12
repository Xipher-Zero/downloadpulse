"""The original-resource search index: a DERIVED, rebuildable projection of
every root request's complete SAFE original resource, for text search.

What a transfer's original resource is, and when a search text matches it,
belong to ``transfers.downloads_read_model`` (``original_resources``: the one
canonical sanitizer's complete output, ``core.presentation_safety
.safe_original_resource_url``, matched as a folded literal substring). This
module only keeps that output searchable without decoding every root request
on every search.

Only the sanitizer's output, folded as the search language folds it, ever
enters the index: userinfo, query values and fragments are dropped before
anything is written, so neither the table nor its derived FTS5 structures can
hold a credential, token, signed component or any other raw part of a
submitted URL. A request with no safe address (a magnet, a torrent file, a
value the sanitizer refuses) has no row.

It is maintained like the event journal's own index (``db.event_journal``):
behind a durable watermark over the requests' rowids (and the canonical
sanitizer contract version its rows were written under), in bounded idempotent
batches (``catch_up``) outside every authoritative transaction, so an index
failure can never refuse an admission. Rows above the watermark are not
missing from a search: the search reads them from the requests themselves
(``unindexed_roots``), so an answer is always complete. ``reset_index`` drops
a broken index for a bounded rebuild; the whole-database reset clears it with
the requests (``clear``).

Rowids of ``transfer_requests`` (a table without an INTEGER PRIMARY KEY) are
stable here: requests are deleted only by the whole-database reset, which
resets this index in the same transaction, DownloadPulse never runs VACUUM,
and backups copy pages (the SQLite backup API). Should the requests' rowids
nevertheless fall below the watermark, ``catch_up`` rebuilds from zero.
"""
from __future__ import annotations

import logging
import sqlite3

from core import search_contract
from db.event_journal import _phrase, fts_supported

try:
    from core.presentation_safety import SAFE_RESOURCE_CONTRACT_VERSION
except ImportError:  # pragma: no cover -- the sanitizer predates contract versions
    SAFE_RESOURCE_CONTRACT_VERSION = 1

logger = logging.getLogger("downloadpulse.resource_search")

INDEX_TABLE = "transfer_resource_index"
FTS_TABLE = "transfer_resource_fts"
# Requests one catch-up pass reads (roots and members alike), so its cost is
# bounded whatever the backlog.
INDEX_BATCH = 2000

SCHEMA = (
    # The derived index's watermark: every request rowid at or below
    # ``indexed_through`` has been read, through the canonical sanitizer
    # contract ``contract`` (``core.presentation_safety
    # .SAFE_RESOURCE_CONTRACT_VERSION``). A different running contract makes
    # every indexed row stale: the index is reset for a bounded rebuild, a
    # data change only, never a schema migration.
    f"""CREATE TABLE IF NOT EXISTS {INDEX_TABLE} (
        id INTEGER PRIMARY KEY CHECK(id = 1),
        indexed_through INTEGER NOT NULL DEFAULT 0,
        contract INTEGER NOT NULL DEFAULT 0)""",
)
# One row per root request with a safe address: its rowid is the request's.
FTS_SCHEMA = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    "url, transfer_id UNINDEXED, tokenize='trigram')"
)


async def ensure_schema(db) -> None:
    """Part of THE schema bootstrap (``db.database.init_db``): additive and
    idempotent. The index is created empty (when the runtime supports FTS5
    trigram) and filled by ``catch_up``; startup never waits on it."""
    if not fts_supported():
        return
    for statement in SCHEMA:
        await db.execute(statement)
    await db.execute(f"INSERT OR IGNORE INTO {INDEX_TABLE}(id, indexed_through, contract) VALUES(1, 0, ?)",
                     (SAFE_RESOURCE_CONTRACT_VERSION,))
    await db.execute(FTS_SCHEMA)
    # The bootstrap's own connection (no row helpers): read by position.
    stored = await (await db.execute(f"SELECT contract FROM {INDEX_TABLE} WHERE id=1")).fetchone()
    if stored is None or int(stored[0]) != SAFE_RESOURCE_CONTRACT_VERSION:
        await _reset(db)


async def present(db) -> bool:
    if not fts_supported():
        return False
    row = await db.fetchone("SELECT 1 AS present FROM sqlite_master WHERE name=?", (FTS_TABLE,))
    return bool(row)


async def _contract(db) -> int | None:
    """The sanitizer contract the indexed rows were written under."""
    row = await db.fetchone(f"SELECT contract FROM {INDEX_TABLE} WHERE id=1")
    return int(row["contract"]) if row else None


async def _watermark(db) -> int:
    row = await db.fetchone(f"SELECT indexed_through FROM {INDEX_TABLE} WHERE id=1")
    return int(row["indexed_through"]) if row else 0


def _indexed_url(payload) -> str | None:
    """A root request payload's indexed text: its complete safe original
    resource, folded, or ``None``."""
    from transfers.downloads_read_model import original_resources

    urls = original_resources([payload]) if payload else []
    return search_contract.fold(urls[0]) if urls else None


async def catch_up(limit: int = INDEX_BATCH) -> int:
    """Read up to ``limit`` requests above the watermark, index the roots
    among them that have a safe address, and advance the watermark, in one
    transaction: a crash leaves both or neither. Returns how many requests it
    read."""
    from db.database import get_db

    async with get_db() as db:
        if not await present(db):
            return 0
        await db.execute("BEGIN IMMEDIATE")
        through = await _watermark(db)
        top = await db.fetchone("SELECT MAX(rowid) AS top FROM transfer_requests")
        if (through and int(top["top"] or 0) < through) or await _contract(db) != SAFE_RESOURCE_CONTRACT_VERSION:
            # The requests were renumbered or replaced without this index, or
            # the canonical sanitizer's contract changed since its rows were
            # written: rebuild from the start rather than trust it.
            await _reset(db)
            through = 0
        rows = await db.fetchall(
            "SELECT rowid AS rid, transfer_id, CASE WHEN parent_id IS NULL THEN payload END AS payload "
            "FROM transfer_requests WHERE rowid > ? ORDER BY rowid LIMIT ?", (through, int(limit)))
        if not rows:
            await db.rollback()
            return 0
        entries = [(int(row["rid"]), url, int(row["transfer_id"]))
                   for row in rows if (url := _indexed_url(row["payload"])) is not None]
        if entries:
            await db.executemany(
                f"INSERT OR REPLACE INTO {FTS_TABLE}(rowid, url, transfer_id) VALUES(?, ?, ?)", entries)
        await db.execute(f"UPDATE {INDEX_TABLE} SET indexed_through=? WHERE id=1", (int(rows[-1]["rid"]),))
        await db.commit()
        return len(rows)


async def _reset(conn) -> None:
    """Empty the index and restart its watermark under the RUNNING sanitizer
    contract."""
    # A contentful FTS5 table: its rows are deleted ('delete-all' is only for
    # contentless or external-content tables).
    await conn.execute(f"DELETE FROM {FTS_TABLE}")
    await conn.execute(f"UPDATE {INDEX_TABLE} SET indexed_through=0, contract=? WHERE id=1",
                       (SAFE_RESOURCE_CONTRACT_VERSION,))


async def reset_index(db=None) -> None:
    """Drop the index's contents and its watermark so ``catch_up`` rebuilds
    it in bounded batches; on the caller's connection (inside its
    transaction) when one is given."""
    from db.database import get_db

    if db is not None:
        if await present(db):
            await _reset(db)
        return
    async with get_db() as conn:
        if not await present(conn):
            return
        await conn.execute("BEGIN IMMEDIATE")
        await _reset(conn)
        await conn.commit()


async def verify_index() -> bool:
    """FTS5's own structural integrity check; a corrupt index is dropped for
    a bounded rebuild. Returns False when it was. The requests are never
    touched."""
    from db.database import get_db

    async with get_db() as db:
        if not await present(db):
            return True
        try:
            await db.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rank) VALUES('integrity-check', 0)")
            await db.commit()
            return True
        except sqlite3.DatabaseError as exc:
            await db.rollback()
            logger.warning("Original-resource search index failed its integrity check and will be rebuilt: %s",
                           type(exc).__name__)
    await reset_index()
    return False


async def clear(db) -> None:
    """The whole-database reset's share, in its transaction: the index is
    emptied with the requests, and its watermark returns to zero because the
    requests' rowids start again."""
    if await present(db):
        await _reset(db)


async def indexed_matches(db, needle: str) -> set[int] | None:
    """The transfers an indexed root's folded safe address holds ``needle``
    (already folded) in, as a literal substring; ``None`` when the index is
    absent. The trigram index narrows the candidates (any text of three or
    more characters, as the journal's own phrase, ``_phrase``); each is then
    checked exactly, so the index decides
    nothing the literal match would not."""
    if not await present(db) or await _contract(db) != SAFE_RESOURCE_CONTRACT_VERSION:
        # Absent, or written under another sanitizer contract (until the
        # next catch-up resets it): never answer from stale rows.
        return None
    if len(needle) >= 3:
        rows = await db.fetchall(
            f"SELECT transfer_id, url FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ?",
            (_phrase(needle),))
    else:
        rows = await db.fetchall(f"SELECT transfer_id, url FROM {FTS_TABLE}")
    return {int(row["transfer_id"]) for row in rows if needle in str(row["url"] or "")}


async def unindexed_roots(db) -> list:
    """The root requests above the watermark (``transfer_id``, ``payload``),
    which a search reads directly so its answer is complete."""
    through = await _watermark(db)
    return await db.fetchall(
        "SELECT transfer_id, payload FROM transfer_requests WHERE rowid > ? AND parent_id IS NULL ORDER BY rowid",
        (through,))
