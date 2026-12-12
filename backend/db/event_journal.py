"""The durable event journal: THE append-only history of what DownloadPulse did.

One row is one occurrence a canonical owner established -- a transfer
transition, a route attempt's end, an execution failure, an operator's file
choice, a backup restored. The owner writes it with ``record`` on its own open
connection, inside the transaction that commits the transition itself, so an
event exists exactly when its transition committed. An occurrence that commits
no database transition of its own (a settings save, a backup file created) goes
through the one standalone path, ``record_now``, after the action succeeded.

The journal decides nothing: nothing reads it to route, retry, select or clean
up. It holds compact facts -- typed by ``category`` (the broad operator filter),
``event_type`` (the precise occurrence), ``severity`` and an optional
``outcome`` -- correlated to the authoritative rows that hold the full truth,
never copies of them. It is never pruned: a transfer's deletion or
consolidation leaves its history, and only the explicit whole-database reset
clears it.

Text is sanitized here, before persistence, so neither the table nor its search
index can ever hold a URL, credential, header or native body.

Search is a DERIVED index (FTS5, trigram) maintained behind a durable
watermark: every journal id at or below ``event_journal_index.indexed_through``
is indexed. It is updated outside the authoritative transaction, so an index
failure can never refuse a transfer transition; ``catch_up`` indexes the tail
idempotently (FTS rows and the watermark commit together) and ``reset_index``
drops a broken index for a bounded rebuild. A search reports how much of the
journal it could not cover instead of presenting a partial answer as complete.
What a search means is ``core.search_contract``'s; this module only executes
its plan against the journal and the index.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from core import search_contract
from core.search_contract import SearchPlan
from core.localization import Coded

logger = logging.getLogger("downloadpulse.event_journal")

# ── taxonomy ────────────────────────────────────────────────────────────────

# The broad, integration-neutral operator filter ("Event Type"). Every
# ``event_type`` is ``<category>.<occurrence>``.
CATEGORIES = (
    "transfer", "routing", "resource", "selection", "consolidation", "execution",
    "recovery", "storage", "extraction", "input", "integration", "configuration",
    "administration",
)
SEVERITIES = ("info", "warning", "error")
PAGE_SIZES = (50, 100, 250)
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 250

MESSAGE_LIMIT = 200
DETAIL_LIMIT = 500
NAME_LIMIT = 255
# Derived-index catch-up batch: what one maintenance pass or one search indexes
# before answering. A larger backlog is reported, never hidden.
INDEX_BATCH = 2000

_TYPE = re.compile(r"[a-z]+\.[a-z0-9_.]{1,80}")
_TOKEN = re.compile(r"[a-z0-9_]{1,64}")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS event_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        occurrence_key TEXT UNIQUE,
        occurred_at REAL NOT NULL,
        category TEXT NOT NULL,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL CHECK(severity IN ('info','warning','error')),
        outcome TEXT,
        subject_kind TEXT NOT NULL,
        subject_id TEXT,
        transfer_id INTEGER,
        related_transfer_id INTEGER,
        integration_id TEXT,
        subject_name TEXT,
        message TEXT NOT NULL,
        detail TEXT,
        error_domain TEXT,
        error_category TEXT,
        error_origin TEXT,
        error_mutation TEXT,
        provenance TEXT)""",
    # The derived search index's watermark, and when this database's journal
    # began (forward history only: nothing before it was ever imported).
    """CREATE TABLE IF NOT EXISTS event_journal_index (
        id INTEGER PRIMARY KEY CHECK(id = 1),
        indexed_through INTEGER NOT NULL DEFAULT 0,
        started_at REAL NOT NULL)""",
)
INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_event_journal_transfer ON event_journal(transfer_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_event_journal_related ON event_journal(related_transfer_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_event_journal_category ON event_journal(category, id)",
    "CREATE INDEX IF NOT EXISTS idx_event_journal_severity ON event_journal(severity, id)",
    "CREATE INDEX IF NOT EXISTS idx_event_journal_category_severity ON event_journal(category, severity, id)",
    "CREATE INDEX IF NOT EXISTS idx_event_journal_occurred ON event_journal(occurred_at)",
)
FTS_TABLE = "event_journal_fts"
FTS_SCHEMA = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    "message, detail, subject_name, content='event_journal', content_rowid='id', tokenize='trigram')"
)
# SQLite's own clock at insert time, inside the writer's lock: commit order and
# occurrence time agree unless the wall clock itself steps back.
_NOW_SQL = "((julianday('now') - 2440587.5) * 86400.0)"


@lru_cache(maxsize=1)
def fts_supported() -> bool:
    """Whether this process's SQLite runtime provides FTS5 with the trigram
    tokenizer. Probed once on a private in-memory database."""
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize='trigram')")
        finally:
            conn.close()
        return True
    except sqlite3.Error:
        return False


async def ensure_schema(db) -> None:
    """Part of THE schema bootstrap (``db.database.init_db``): additive and
    idempotent. The search index is created empty when the runtime supports it
    and is never rebuilt here; startup does not wait on indexing."""
    for statement in SCHEMA:
        await db.execute(statement)
    await db.execute(
        f"INSERT OR IGNORE INTO event_journal_index(id, indexed_through, started_at) VALUES(1, 0, {_NOW_SQL})")
    for statement in INDEXES:
        await db.execute(statement)
    if fts_supported():
        await db.execute(FTS_SCHEMA)
    else:
        logger.warning("SQLite FTS5 trigram support is unavailable: Activity Log text search is disabled")


# ── writing ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class JournalEvent:
    category: str
    event_type: str
    severity: str
    message: str
    subject_kind: str
    subject_id: Any = None
    transfer_id: int | None = None
    # A second transfer the occurrence involves (consolidation: the canonical
    # owner of a contributor's artifacts). Searching either id finds it.
    related_transfer_id: int | None = None
    integration_id: str | None = None
    outcome: str | None = None
    detail: str | None = None
    # A ``transfers.errors.NormalizedError``; only its classification and its
    # already-sanitized diagnostic are kept, never the envelope.
    error: Any = None
    # ``<table>:<id>`` of the canonical row holding the full facts. It may
    # outlive that row; it is a reference, never a promise.
    provenance: str | None = None
    # Deterministic identity of an occurrence whose owner can be re-entered
    # without a guarding state change; a replay then finds the event already
    # recorded. ``None`` where the co-committed transition is itself the
    # once-only guard.
    occurrence_key: str | None = None
    subject_name: str | None = None


def _safe(value, limit: int) -> str | None:
    from transfers.errors import safe_diagnostic

    if value is None:
        return None
    text = " ".join(safe_diagnostic(str(value), limit=limit * 2).split())
    return text[:limit] or None


def _token(value) -> str | None:
    text = str(value or "").strip().lower()
    return text if _TOKEN.fullmatch(text) else None


def _validated(event: JournalEvent) -> JournalEvent:
    if event.category not in CATEGORIES:
        raise ValueError(f"unknown event category {event.category!r}")
    if not _TYPE.fullmatch(event.event_type) or not event.event_type.startswith(event.category + "."):
        raise ValueError(f"event type {event.event_type!r} is not in category {event.category!r}")
    if event.severity not in SEVERITIES:
        raise ValueError(f"unknown event severity {event.severity!r}")
    if event.outcome is not None and not _TOKEN.fullmatch(event.outcome):
        raise ValueError(f"invalid event outcome {event.outcome!r}")
    if not _TOKEN.fullmatch(event.subject_kind):
        raise ValueError(f"invalid event subject kind {event.subject_kind!r}")
    return event


async def record(db, event: JournalEvent) -> bool:
    """Append ``event`` on the caller's open connection, inside the caller's
    transaction: it commits or rolls back with the transition it describes.
    A failure raises, failing that transaction, exactly like any other row the
    transition writes. Returns False only when ``occurrence_key`` was already
    recorded."""
    event = _validated(event)
    name = event.subject_name
    if name is None and event.transfer_id is not None:
        # The transfer as it is known at this moment: the title the Downloads list shows
        # (its files' names once there are any, else what it was submitted as), read in
        # this same transaction. A media link is "watch" until its title is known, and
        # every event after that carries the title (operator, 2026-11-19). The
        # lists' provisional "<site> Download (Name Pending)" (or "(Name
        # Unavailable)") is a projection said in each reader's language, never
        # recorded here.
        from transfers.presentation_repository import transfer_display_names
        name = (await transfer_display_names(db, (int(event.transfer_id),), provisional=False)).get(
            int(event.transfer_id))
    error = event.error
    detail = event.detail
    if detail is None and error is not None and getattr(error, "diagnostic", ""):
        detail = error.diagnostic
    cursor = await db.execute(
        f"""INSERT INTO event_journal(occurrence_key, occurred_at, category, event_type, severity, outcome,
                subject_kind, subject_id, transfer_id, related_transfer_id, integration_id, subject_name,
                message, detail, error_domain, error_category, error_origin, error_mutation, provenance)
            VALUES(?, {_NOW_SQL}, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(occurrence_key) DO NOTHING""",
        (
            _safe(event.occurrence_key, 240), event.category, event.event_type, event.severity, event.outcome,
            event.subject_kind, _safe(event.subject_id, 128),
            None if event.transfer_id is None else int(event.transfer_id),
            None if event.related_transfer_id is None else int(event.related_transfer_id),
            _safe(event.integration_id, 128), _safe(name, NAME_LIMIT),
            _safe(event.message, MESSAGE_LIMIT) or event.event_type, _safe(detail, DETAIL_LIMIT),
            _token(getattr(error, "domain", None)), _token(getattr(error, "category", None)),
            _token(getattr(error, "origin", None)), _token(getattr(error, "mutation", None)),
            _safe(event.provenance, 240),
        ),
    )
    return bool(cursor.rowcount)


async def record_now(event: JournalEvent) -> bool:
    """THE standalone path, for an occurrence whose action commits no database
    transition of its own and has already succeeded: one short transaction of
    its own, after the fact. A failure is logged and reported as False; it
    never undoes or fails the action, which is already true."""
    from db.database import get_db

    try:
        async with get_db() as db:
            await record(db, event)
            await db.commit()
        return True
    except Exception as exc:
        logger.warning("Event journal write failed for %s: %s", event.event_type, type(exc).__name__)
        return False


# ── derived search index ────────────────────────────────────────────────────


async def _fts_present(db) -> bool:
    if not fts_supported():
        return False
    row = await db.fetchone("SELECT 1 AS present FROM sqlite_master WHERE name=?", (FTS_TABLE,))
    return bool(row)


async def catch_up(limit: int = INDEX_BATCH) -> int:
    """Index up to ``limit`` journal rows above the watermark and advance it,
    in one transaction: a crash leaves both or neither, so no row is ever
    indexed twice or skipped. Returns how many rows it indexed."""
    from db.database import get_db

    async with get_db() as db:
        if not await _fts_present(db):
            return 0
        await db.execute("BEGIN IMMEDIATE")
        mark = await db.fetchone("SELECT indexed_through FROM event_journal_index WHERE id=1")
        through = int(mark["indexed_through"]) if mark else 0
        rows = await db.fetchall(
            "SELECT id, message, detail, subject_name FROM event_journal WHERE id > ? ORDER BY id LIMIT ?",
            (through, int(limit)))
        if not rows:
            await db.rollback()
            return 0
        await db.executemany(
            f"INSERT INTO {FTS_TABLE}(rowid, message, detail, subject_name) VALUES(?, ?, ?, ?)",
            [(row["id"], row["message"], row["detail"], row["subject_name"]) for row in rows])
        await db.execute("UPDATE event_journal_index SET indexed_through=? WHERE id=1", (rows[-1]["id"],))
        await db.commit()
        return len(rows)


async def reset_index(db=None) -> None:
    """Drop the derived index's contents and its watermark so ``catch_up``
    rebuilds it in bounded batches. Used when the index is found broken; on
    the caller's connection (inside its transaction) when one is given."""
    from db.database import get_db

    async def _reset(conn) -> None:
        if await _fts_present(conn):
            await conn.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('delete-all')")
        await conn.execute("UPDATE event_journal_index SET indexed_through=0 WHERE id=1")

    if db is not None:
        await _reset(db)
        return
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await _reset(conn)
        await conn.commit()


async def verify_index() -> bool:
    """FTS5's own structural integrity check of the derived index (internal
    consistency only: rows above the watermark are legitimately absent). A
    corrupt index -- one SQLite may otherwise answer from as if it were
    merely empty -- is dropped for a bounded rebuild. Returns False when it
    was. The journal itself is never touched."""
    from db.database import get_db

    async with get_db() as db:
        if not await _fts_present(db):
            return True
        try:
            await db.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rank) VALUES('integrity-check', 0)")
            await db.commit()
            return True
        except sqlite3.DatabaseError as exc:
            await db.rollback()
            logger.warning("Event search index failed its integrity check and will be rebuilt: %s", exc)
    await reset_index()
    return False


async def clear(db) -> None:
    """The explicit whole-database reset's share: every journal row and the
    whole derived index, in the reset's own transaction. Ids keep ascending
    afterwards (the sequence is kept), so no navigation cursor taken before the
    reset can ever alias an event recorded after it."""
    await db.execute("DELETE FROM event_journal")
    if await _fts_present(db):
        await db.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('delete-all')")
    # Nothing at or below the last id ever allocated remains to be indexed.
    await db.execute("""UPDATE event_journal_index SET indexed_through=COALESCE(
        (SELECT seq FROM sqlite_sequence WHERE name='event_journal'), 0) WHERE id=1""")


async def pending_index_rows(db, bound: int) -> int:
    """Rows not yet indexed, counted up to ``bound`` (an exact count below it)."""
    mark = await db.fetchone("SELECT indexed_through FROM event_journal_index WHERE id=1")
    through = int(mark["indexed_through"]) if mark else 0
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM (SELECT 1 FROM event_journal WHERE id > ? LIMIT ?)", (through, int(bound)))
    return int(row["n"]) if row else 0


# ── reading ─────────────────────────────────────────────────────────────────


class SearchUnavailable(Coded, RuntimeError):
    """Text search cannot run on this installation right now; ``message`` is
    safe to show."""


def _phrase(text: str) -> str:
    # THE translation of a plan's literal text into FTS5: one string, which
    # with the trigram tokenizer matches as a contiguous, case-insensitive
    # substring -- punctuation, spaces and quotes included -- never as query
    # syntax.
    return '"' + text.replace('"', '""') + '"'


# One explicit Last-page jump counts the frozen, filtered snapshot -- never an
# ordinary page -- and never past this many matches: the count walks the same
# index the page does and stops here, so its cost is bounded whatever the
# journal holds (measured: ~30 ms unfiltered, ~270 ms for a text match on every
# row, warm). A larger match set cannot be proven cheaply and is refused.
LAST_PAGE_COUNT_LIMIT = 500_000


class LastPageUnavailable(Coded, RuntimeError):
    """The final page of this investigation cannot be proven right now;
    ``message`` is safe to show."""


# The events of one transfer: as their subject or as the related transfer (a
# consolidation's owner, a claim's claimant) -- the correlation of ``#id``
# search and Transfer Details.
_MEMBERSHIP = "(j.transfer_id = ? OR j.related_transfer_id = ?)"
# The By-item view counts a group's matching events no further than this
# (its header then says "more than"): one bounded walk of the group's own
# indexes per group on the page, never of the journal.
GROUP_COUNT_LIMIT = 999
# The grouped walk reads the newest-first predicate this many references at a time.
GROUP_WALK_CHUNK = 500
_EVENT_COLUMNS = """j.id, j.occurred_at, j.category, j.event_type, j.severity, j.outcome, j.subject_kind,
                       j.subject_id, j.transfer_id, j.related_transfer_id, j.integration_id, j.subject_name,
                       j.message, j.detail, j.error_category, j.error_domain,
                       strftime('%Y-%m-%dT%H:%M:%fZ', j.occurred_at, 'unixepoch') AS occurred_at_iso,
                       EXISTS(SELECT 1 FROM torrents t WHERE t.id = j.transfer_id AND t.status != 'deleted')
                           AS transfer_available"""


def _predicate(*, member: bool, category: str | None, severity: str | None, since: float | None,
               search: SearchPlan | None, text: str | None, upper: int,
               attributed: tuple = ()) -> tuple[list[str], list]:
    """THE filter predicate of a page, as SQL clauses over ``event_journal j``
    (the caller adds the id bounds), in one of two forms with one meaning:

    * the walk form (``member=False``) lets the planner walk the most
      selective filter's own index in id order (``idx_event_journal_category``
      ...), the newest-first page every view walks;
    * the member form (``member=True``) is checked per event of transfers
      whose two indexes drive the query (``_MEMBERSHIP``, ``_tally``): every
      column test is unary-plus'd so no filter index is chosen over them, and
      text is membership in ``m`` -- the statement's own list of the index's
      matches in its id range (``_text_matches``), read once per statement
      however many events or transfers it checks. A filter that matches most
      of the journal then costs the transfers' events, not the journal's
      (``test_activity_log_filtering_contract`` pins both plans).

    ``text`` is the index phrase (``_phrase``) when the plan's text is
    answerable; the walk form leaves an index-driven text search (no ``#id``)
    to the caller. ``attributed``: the transfers the plan's text names by
    their original resource (``transfers.downloads_read_model
    .original_resource_matches``), whose events -- as subject or related
    transfer, exactly as ``#id`` correlates them -- match too."""
    plus = "+" if member else ""
    clauses: list[str] = []
    params: list = []
    if category:
        clauses.append(f"{plus}j.category = ?")
        params.append(category)
    if severity:
        clauses.append(f"{plus}j.severity = ?")
        params.append(severity)
    if since is not None:
        # The first id at or after the window start bounds the walk, so a
        # window never scans the history older than it.
        clauses.append(f"""j.id >= COALESCE((SELECT w.id FROM event_journal w WHERE w.occurred_at >= ?
            ORDER BY w.occurred_at LIMIT 1), 9223372036854775807) AND {plus}j.occurred_at >= ?""")
        params.extend([float(since), float(since)])
    alternatives: list[str] = []
    alternative_params: list = []
    if search is not None and search.transfer_id is not None:
        alternatives.append(f"{plus}j.transfer_id = ? OR {plus}j.related_transfer_id = ?")
        alternative_params.extend([search.transfer_id, search.transfer_id])
    if attributed:
        ids = json.dumps([int(ref) for ref in attributed])
        alternatives.append(f"{plus}j.transfer_id IN (SELECT value FROM json_each(?)) "
                            f"OR {plus}j.related_transfer_id IN (SELECT value FROM json_each(?))")
        alternative_params.extend([ids, ids])
    if text is not None:
        if member:
            alternatives.append("j.id IN m")
        else:
            alternatives.append(f"j.id IN (SELECT rowid FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ? "
                                "AND rowid <= ?)")
            alternative_params.extend([text, upper])
    if alternatives:
        clauses.append("(" + " OR ".join(alternatives) + ")")
        params.extend(alternative_params)
    return clauses, params


def _text_matches(text: str, low: int, high: int) -> tuple[str, list]:
    """The common table ``m`` a member-form predicate's text reads: the
    derived index's matches for ``text`` with ids in ``[low, high]``."""
    return (f"m(id) AS (SELECT rowid FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ? AND rowid >= ? AND rowid <= ?)",
            [text, int(low), int(high)])


async def _tally(db, refs, *, low: int, high: int, member: tuple[list[str], list], text: str | None,
                 bound: int) -> dict[int, int]:
    """How many of each transfer's events with ids in ``[low, high]`` match
    the page's predicate (``member``, its member form; ``text`` its index
    phrase), each counted no further than ``bound``: ONE statement for every
    transfer in ``refs``, each walked on its own two indexes and stopping at
    ``bound`` (1: whether any matches)."""
    refs = list(dict.fromkeys(int(ref) for ref in refs))
    if not refs:
        return {}
    clauses, params = member
    tail = "".join(f" AND {clause}" for clause in clauses)
    lead, lead_params = _text_matches(text, low, high) if text is not None else ("", [])
    marks = ",".join("(?)" for _ in refs)
    rows = await db.fetchall(
        f"WITH {lead + ', ' if lead else ''}g(ref) AS (VALUES {marks}) "
        "SELECT g.ref AS ref, (SELECT COUNT(*) FROM (SELECT 1 FROM event_journal j WHERE j.id >= ? AND j.id <= ? "
        f"AND (j.transfer_id = g.ref OR j.related_transfer_id = g.ref){tail} LIMIT ?)) AS n FROM g",
        [*lead_params, *refs, int(low), int(high), *params, int(bound)])
    return {int(row["ref"]): int(row["n"]) for row in rows}


async def _grouped_walk(db, walk, *, limit: int, before: int | None, snapshot: int, upper: int,
                        member: tuple[list[str], list],
                        text: str | None) -> tuple[list[tuple[str, int, int]], bool]:
    """The By-item view's entries on one page: ``(kind, ref, newest_id)``,
    ``kind`` ``"transfer"`` (``ref`` its id) or ``"event"`` (``ref`` the id of
    an event that names no transfer), newest first, and whether more follow.

    It walks the page's own newest-first predicate (``walk(bound)``: at most
    ``GROUP_WALK_CHUNK`` matches at or below ``bound``, newest first, every
    stream of the page merged by id) from the page's upper bound
    and keeps each entry the first time it is met, which is at its newest
    matching event: the walk IS the order. An event that names two transfers
    (subject and related) places both, together -- an event's entries are
    never split across pages, so a page may hold ``limit + 1``. The walk
    stops at the first event that would place an entry beyond ``limit``.

    The next page starts below the last entry's newest id (``before``). A
    transfer met there that has a matching event at or above ``before`` (up
    to the frozen ``snapshot``) was placed on an earlier page -- every event
    from the snapshot down to ``before`` was walked by the pages before -- and
    is skipped: decided for every transfer a chunk of the walk meets in ONE
    statement (``_tally``), each on its own indexes (``member``, the same
    predicate in its member form). No group repeats, none is skipped, and
    nothing is counted ahead."""
    entries: list[tuple[str, int, int]] = []
    placed: set[int] = set()
    earlier: set[int] = set()
    checked: set[int] = set()
    bound, more = upper, False
    while not more:
        chunk = await walk(bound)
        referenced = [[int(ref) for ref in (row["transfer_id"], row["related_transfer_id"]) if ref is not None]
                      for row in chunk]
        if before is not None:
            unknown = [ref for refs in referenced for ref in refs if ref not in placed and ref not in checked]
            found = await _tally(db, unknown, low=int(before), high=snapshot, member=member, text=text, bound=1)
            earlier.update(ref for ref, count in found.items() if count)
            checked.update(unknown)
        for row, refs in zip(chunk, referenced):
            event_id = int(row["id"])
            refs = list(dict.fromkeys(refs))
            fresh = [] if refs else [("event", event_id)]
            for ref in refs:
                if ref not in placed and ref not in earlier:
                    fresh.append(("transfer", ref))
            if not fresh:
                continue
            if len(entries) >= limit:
                more = True
                break
            for kind, ref in fresh:
                entries.append((kind, ref, event_id))
                if kind == "transfer":
                    placed.add(ref)
        if len(chunk) < GROUP_WALK_CHUNK:
            break
        bound = int(chunk[-1]["id"]) - 1
    return entries, more


async def _grouped_items(db, entries, *, snapshot: int, member: tuple[list[str], list],
                         text: str | None) -> list[dict]:
    """The By-item page's items for ``entries`` (``_grouped_walk``): an event
    that names no transfer is itself (``{"kind": "event", "event"}``, exactly
    an Everything row); a transfer is its group header -- its CURRENT title
    and availability, read only (``transfer_group_heads``), its newest
    matching event's time and how many of its events match within the
    snapshot (bounded: ``events_more`` past ``GROUP_COUNT_LIMIT``; one
    statement for the page, ``_tally``). A group's
    events themselves are a page of ``transfer=<id>``, asked for when it is
    expanded, never here."""
    if not entries:
        return []
    from transfers.presentation_repository import transfer_group_heads

    ids = sorted({newest for _kind, _ref, newest in entries})
    marks = ",".join("?" for _ in ids)
    rows = {int(row["id"]): row for row in await db.fetchall(
        f"SELECT {_EVENT_COLUMNS} FROM event_journal j WHERE j.id IN ({marks})", ids)}
    transfers = [ref for kind, ref, _newest in entries if kind == "transfer"]
    heads = await transfer_group_heads(db, transfers)
    counts = await _tally(db, transfers, low=0, high=snapshot, member=member, text=text, bound=GROUP_COUNT_LIMIT + 1)
    items = []
    for kind, ref, newest in entries:
        row = rows[newest]
        if kind == "event":
            # An event that names no transfer: no name of a transfer changed.
            items.append({"kind": "event", "event": {**_public(row), "original_resource": None}})
            continue
        count = counts.get(ref, 0)
        head = heads.get(ref)
        items.append({
            "kind": "transfer",
            "transfer_id": ref,
            "newest_id": newest,
            "newest_at": row["occurred_at_iso"],
            "events": min(count, GROUP_COUNT_LIMIT),
            "events_more": count > GROUP_COUNT_LIMIT,
            # No transfer row at all (never expected: only the whole-database
            # reset deletes one, and it clears the journal with it): the name
            # its newest event recorded, and unavailable.
            "name": head["name"] if head else row["subject_name"],
            "name_parts": head["name_parts"] if head else None,
            "available": bool(head and head["available"]),
            "consolidated_into": head["consolidated_into"] if head else None,
        })
    return items


async def _page_result(db, items: list, *, limit: int, snapshot: int, since: float | None,
                       search: SearchPlan | None, status: str, pending: int) -> dict:
    """What every page says besides its items and its own continuation."""
    newer_probe = await db.fetchone("SELECT EXISTS(SELECT 1 FROM event_journal WHERE id > ?) AS newer",
                                    (int(snapshot),))
    started = await db.fetchone("SELECT started_at FROM event_journal_index WHERE id=1")
    return {
        "items": items,
        "limit": limit,
        "snapshot": int(snapshot),
        "newer_available": bool(newer_probe and newer_probe["newer"]),
        # The time-window cutoff this page filtered by (None without one).
        "window_start": since,
        "history_started_at": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(started["started_at"])))
                               if started else None),
        "search": search_contract.describe(
            search, status, search_contract.FINAL_BOUNDED if status == search_contract.COMPLETE
            else search_contract.FINAL_UNPROVEN, pending),
    }


async def page(db, *, limit: int, before: int | None, snapshot: int | None, category: str | None,
               severity: str | None, since: float | None, search: SearchPlan | None,
               after: int | None = None, last: bool = False, transfer: int | None = None,
               grouped: bool = False, attributed: tuple = ()) -> dict:
    """One newest-first page of the journal at or below ``snapshot``.

    Navigation is by the unique, commit-ordered id, so one frozen snapshot and
    one filter set partition the matching events into fixed pages of ``limit``
    from the newest: ``before`` (exclusive upper bound) walks to the older
    page, ``after`` (exclusive lower bound) to the newer one, and ``last``
    jumps to the final page -- the remainder of that partition, located by ONE
    bounded count of the snapshot's matches. ``snapshot`` freezes the newest
    edge and the journal is append-only beneath it, so events committed
    meanwhile never shift, duplicate or skip a page; ``since`` is the
    investigation's own fixed cutoff, reported back as ``window_start``. Every
    predicate -- search
    included -- applies before LIMIT; ``limit + 1`` rows decide each
    direction's continuation without counting the journal, and at most
    ``limit + 1`` older index entries tell whether a page lies beyond the next
    (``more_after_next``).

    ``transfer`` narrows the page to one transfer's events -- as their subject
    or as the related transfer, the correlation of ``#id`` search and Transfer
    Details -- AND every other predicate (``#id`` search is an alternative,
    this a restriction). Its transfer's two indexes drive the walk whatever
    else is filtered (``_predicate``'s member form), so its cost follows the
    transfer's history, never the journal's.

    ``attributed`` (with a text search): the transfers whose original
    resource holds the text (``_predicate``); every event of theirs matches.
    The text index still drives its own stream; the attributed transfers'
    events are a second stream on their own indexes, and the two are merged
    by id, each read no further than the page needs.

    ``grouped`` is the Activity Log's By-item view (``_grouped_page``): the
    same predicate, walked the same way, presented as one entry per transfer
    plus every event that names no transfer. Read only, like every page."""
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    if snapshot is None:
        top = await db.fetchone("SELECT COALESCE(MAX(id), 0) AS id FROM event_journal")
        snapshot = int(top["id"])
    # ONE inclusive upper bound: SQLite seeks a rowid range on a single
    # bound, so two would walk every row between them.
    upper = int(snapshot) if before is None else min(int(snapshot), int(before) - 1)
    status, pending = search_contract.COMPLETE, 0
    # The phrase the derived index can answer for the plan's text (None
    # without text, or while the index cannot answer it at all).
    text = None
    if search is not None and search.text is not None:
        if not await _fts_present(db):
            if search.transfer_id is None:
                raise SearchUnavailable("Text search is unavailable on this installation "
                                        "(its SQLite runtime has no FTS5 trigram support).",
                                        code="search.unavailable_runtime")
            status = search_contract.UNAVAILABLE
        else:
            pending = await pending_index_rows(db, INDEX_BATCH + 1)
            status = search_contract.COMPLETE if pending == 0 else search_contract.INDEX_INCOMPLETE
            text = _phrase(search.text)
    attributed = tuple(attributed or ()) if search is not None and search.text is not None else ()
    filters = dict(category=category, severity=severity, since=since, search=search, text=text, upper=upper,
                   attributed=attributed)
    match: list = []
    # A statement's leading common table (``_text_matches``), when it has one.
    lead, lead_params = "", []
    if transfer is not None:
        # One transfer's history: its indexes drive, every filter is checked per event.
        text_driven = False
        member, member_params = _predicate(member=True, **filters)
        clauses = ["j.id <= ?", _MEMBERSHIP, *member]
        params: list = [upper, int(transfer), int(transfer), *member_params]
        if text is not None:
            lead, lead_params = _text_matches(text, 0, upper)
            lead = f"WITH {lead} "
    else:
        # Text alone: the index drives the page, newest match first from the
        # cursor bound, and every other filter is checked per match -- the
        # walk stops at the page instead of first collecting every match the
        # history holds. Transfers the text names by their original resource
        # (``attributed``) do not change that: their events are a second
        # stream, driven by the transfers' own two indexes, merged by id.
        text_driven = text is not None and search.transfer_id is None
        if text_driven:
            match = [text]
            filters["text"] = None
        walk, walk_params = _predicate(member=False, **{**filters, "attributed": () if text_driven else attributed})
        clauses = ["j.id <= ?", *walk]
        params = [upper, *walk_params]
    source = f"{FTS_TABLE} f CROSS JOIN event_journal j ON j.id = f.rowid" if text_driven else "event_journal j"
    key = "f.rowid" if text_driven else "j.id"
    # The attributed stream (text-driven pages only): every event of the
    # attributed transfers, as subject or related transfer -- one seek of
    # each transfer's own index (``idx_event_journal_transfer``,
    # ``idx_event_journal_related``) -- with every other filter checked per
    # event in the member form. Its cost follows those transfers' histories,
    # never the journal's.
    streams = [(source, key, clauses, params, match)]
    if text_driven and attributed:
        refs = json.dumps([int(ref) for ref in attributed])
        others, other_params = _predicate(member=True, **{**filters, "search": None, "text": None, "attributed": ()})
        streams.append((
            "(SELECT id FROM event_journal WHERE transfer_id IN (SELECT value FROM json_each(?)) "
            "UNION SELECT id FROM event_journal WHERE related_transfer_id IN (SELECT value FROM json_each(?))) a "
            "CROSS JOIN event_journal j ON j.id = a.id",
            "a.id", ["a.id <= ?", *others], [upper, *other_params], [refs, refs]))

    def where(*bounds: tuple[str, int]) -> list[tuple[str, str, str, list]]:
        """The one filter predicate, plus id bounds on the walking key: per
        stream, ``(source, key, sql, values)``."""
        found = []
        for stream_source, stream_key, stream_clauses, stream_params, stream_head in streams:
            extra = [f"{stream_key} {op} ?" for op, _ in bounds]
            values = [value for _, value in bounds]
            if stream_key == "f.rowid":
                head = [f"f.{FTS_TABLE} MATCH ? AND f.rowid <= ?", *extra]
                found.append((stream_source, stream_key, " AND ".join(head + stream_clauses),
                              [*stream_head, upper, *values, *stream_params]))
            else:
                found.append((stream_source, stream_key, " AND ".join(stream_clauses + extra),
                              [*stream_head, *stream_params, *values]))
        return found

    async def rows(predicate: list, direction: str, count: int, columns: str = _EVENT_COLUMNS) -> list:
        """The first ``count`` matches in ``direction`` by id: each stream
        read no further than ``count`` on its own key, then merged by id
        (an event two streams both match is one)."""
        merged: dict[int, Any] = {}
        for stream_source, stream_key, sql, values in predicate:
            for row in await db.fetchall(
                    f"""{lead}SELECT {stream_key} AS walk_id, {columns}
                        FROM {stream_source} WHERE {sql}
                        ORDER BY {stream_key} {direction} LIMIT ?""",
                    [*lead_params, *values, count]):
                merged.setdefault(int(row["walk_id"]), row)
        ordered = sorted(merged, reverse=direction == "DESC")[:count]
        return [merged[ref] for ref in ordered]

    async def matches(predicate: list, bound: int) -> int:
        selects = [f"SELECT {stream_key} AS id FROM {stream_source} WHERE {sql}"
                   for stream_source, stream_key, sql, _values in predicate]
        values = [value for *_head, stream_values in predicate for value in stream_values]
        row = await db.fetchone(f"{lead}SELECT COUNT(*) AS n FROM ({' UNION '.join(selects)} LIMIT ?)",
                                [*lead_params, *values, bound])
        return int(row["n"]) if row else 0

    if grouped:
        member_form = _predicate(member=True, **{**filters, "text": text})
        async def walk(bound: int) -> list:
            return await rows(where(("<=", bound)), "DESC", GROUP_WALK_CHUNK,
                              columns="j.id AS id, j.transfer_id, j.related_transfer_id")

        found, more = await _grouped_walk(db, walk, limit=limit, before=before, snapshot=int(snapshot),
                                          upper=upper, member=member_form, text=text)
        items = await _grouped_items(db, found, snapshot=int(snapshot), member=member_form, text=text)
        oldest = found[-1][2] if found else None
        result = await _page_result(db, items, limit=limit, snapshot=snapshot, since=since, search=search,
                                    status=status, pending=pending)
        # Groups are found by walking from the newest: the next page starts
        # below this page's last entry; how many lie beyond is never counted.
        result.update(view="grouped", has_more=more, next_before=oldest if more else None, more_after_next=None)
        return result

    final_page = None
    has_newer = None
    if last:
        # The final page is the REMAINDER of the newest-first partition, so it
        # needs the number of matches in exactly this snapshot and filter --
        # counted once, bounded, and only when that number is authoritative.
        if status != search_contract.COMPLETE:
            raise LastPageUnavailable(
                "The last page can't be found while text search is unavailable." if status == search_contract.UNAVAILABLE
                else "The last page can't be found while recent events are still being indexed. Try again shortly.",
                code="activity.last_page_search_unavailable" if status == search_contract.UNAVAILABLE
                else "activity.last_page_indexing")
        total = await matches(where(), LAST_PAGE_COUNT_LIMIT + 1)
        if total > LAST_PAGE_COUNT_LIMIT:
            raise LastPageUnavailable("This history is too large to count for a direct jump to the last page.",
                                      code="activity.last_page_too_large")
        final_page = max(1, -(-total // limit))
        found = list(reversed(await rows(where(), "ASC", total - (final_page - 1) * limit)))
        has_newer = final_page > 1
    elif after is not None:
        # The newer neighbour: the ``limit`` matches just above ``after``.
        newer = await rows(where((">", int(after))), "ASC", limit + 1)
        has_newer = len(newer) > limit
        found = list(reversed(newer[:limit]))
    else:
        found = await rows(where(), "DESC", limit + 1)
    items = found[:limit]
    oldest = int(items[-1]["id"]) if items else None
    older = 0
    if oldest is not None and not last and (after is not None or len(found) > limit):
        older = await matches(where(("<", oldest)), limit + 1)
    result = await _page_result(db, await _name_provenance(db, [_public(row) for row in items]), limit=limit,
                                snapshot=snapshot, since=since,
                                search=search, status=status, pending=pending)
    result.update(has_more=older > 0, next_before=oldest if older > 0 else None,
                  # Whether a page lies beyond the next one: the older matches exceed one page.
                  more_after_next=older > limit)
    if has_newer is not None:
        result["has_newer"] = has_newer
    if final_page is not None:
        result["page"] = final_page
    return result


async def _name_provenance(db, events: list[dict]) -> list[dict]:
    """Each public event's ``original_resource``: the complete safe original
    resource (``core.presentation_safety.safe_original_resource_url``, the
    one shared with Details and search) beneath a CHANGED transfer name --
    an event whose recorded name (``subject_name``, written with the event
    and never rewritten) differs from the name its transfer's previous event
    recorded, as a media link's events read "watch" until its title is
    known. Shown only where it is the one link that transfer was submitted
    as; a group's or alternates' change, or a transfer whose submitted link
    is no longer known or has no safe address, says none rather than choose
    one. Read from immutable facts at read time: nothing is recorded or
    backfilled. ``None`` everywhere else. One statement for the page's
    previous names, each one seek of the transfer's own index, and one for
    its submitted links."""
    for event in events:
        event["original_resource"] = None
    named = [event for event in events if event["transfer_id"] is not None and event["name"]]
    if not named:
        return events
    marks = ",".join("(?, ?)" for _ in named)
    rows = await db.fetchall(
        f"WITH p(id, ref) AS (VALUES {marks}) SELECT p.id AS id, (SELECT j.subject_name FROM event_journal j "
        "WHERE j.transfer_id = p.ref AND j.id < p.id ORDER BY j.id DESC LIMIT 1) AS previous FROM p",
        [value for event in named for value in (event["id"], int(event["transfer_id"]))])
    previous = {int(row["id"]): row["previous"] for row in rows}
    changed = [event for event in named
               if previous.get(event["id"]) is not None and previous[event["id"]] != event["name"]]
    if not changed:
        return events
    from transfers.downloads_read_model import single_root_original_resources

    resources = await single_root_original_resources(db, {int(event["transfer_id"]) for event in changed})
    for event in changed:
        event["original_resource"] = resources.get(int(event["transfer_id"]))
    return events


def _public(row: dict) -> dict:
    return {
        "id": int(row["id"]),
        "occurred_at": row["occurred_at_iso"],
        "category": row["category"],
        "type": row["event_type"],
        "severity": row["severity"],
        "outcome": row["outcome"],
        "subject_kind": row["subject_kind"],
        "subject_id": row["subject_id"],
        "transfer_id": row["transfer_id"],
        "related_transfer_id": row["related_transfer_id"],
        "transfer_available": bool(row["transfer_available"]),
        "integration_id": row["integration_id"],
        "name": row["subject_name"],
        "message": row["message"],
        "detail": row["detail"],
        "error_category": row["error_category"],
        "error_domain": row["error_domain"],
    }


async def transfer_events(db, transfer_id: int, limit: int = 50) -> list[dict]:
    """The newest events correlated to one transfer (Transfer Details): as
    its subject or as the related transfer -- the same correlation as the
    Activity Log's exact transfer id search."""
    return await db.fetchall(
        """SELECT id, CASE severity WHEN 'warning' THEN 'warn' ELSE severity END AS level, message,
                  strftime('%Y-%m-%dT%H:%M:%fZ', occurred_at, 'unixepoch') AS created_at
           FROM event_journal WHERE transfer_id=? OR related_transfer_id=? ORDER BY id DESC LIMIT ?""",
        (int(transfer_id), int(transfer_id), int(limit)))


async def latest_id(db) -> int:
    """The newest committed journal id (0 for an empty journal): the same
    newest edge a first page freezes as its ``snapshot``. One rowid seek; on
    its own connection it can only ever see committed rows."""
    row = await db.fetchone("SELECT COALESCE(MAX(id), 0) AS id FROM event_journal")
    return int(row["id"]) if row else 0


# The journal categories whose occurrences a transfer's completion resolves:
# its delivery (and the questions on the way). Every other category's error --
# post-processing, provider resource cleanup, storage, consolidation -- outlives
# the completion (``away_summary``).
HEALED_BY_COMPLETION = ("execution", "routing", "recovery", "selection", "input", "transfer")


async def away_summary(db, since: int) -> dict:
    """What happened after journal id ``since`` (a released desktop window's
    position at its release), for the summary its relaunched window shows:

    - ``completed``/``failed``: the transfers that completed / failed, each once;
    - ``attention``: what waits on the operator or went wrong and is not yet
      said by those -- each transfer that asked for input (``input.requested``,
      ``transfer.input_required``), whose recovery waits for the operator
      (``recovery.decided`` ``wait_for_operator``) or that recorded an error;
      and each other error, once per subject. A failure says all of its
      transfer's own (its causes are that failure, said once). A completion
      says only what it heals -- delivery (``HEALED_BY_COMPLETION``: execution,
      routing, recovery, selection, input, the lifecycle) -- so an error that
      outlives it (post-processing, provider cleanup, storage, ...) still counts;
    - ``through``: the newest id read.

    One range read of the primary key from ``since``."""
    healed = ", ".join(f"'{category}'" for category in HEALED_BY_COMPLETION)
    row = await db.fetchone(f"""WITH r AS (SELECT * FROM event_journal WHERE id > ?),
        failed AS (SELECT DISTINCT transfer_id FROM r WHERE transfer_id IS NOT NULL AND event_type = 'transfer.failed'),
        completed AS (SELECT DISTINCT transfer_id FROM r WHERE transfer_id IS NOT NULL AND event_type = 'transfer.completed')
        SELECT
          (SELECT COUNT(DISTINCT transfer_id) FROM r WHERE event_type = 'transfer.completed') AS completed,
          (SELECT COUNT(DISTINCT transfer_id) FROM r WHERE event_type = 'transfer.failed') AS failed,
          (SELECT COUNT(*) FROM (SELECT DISTINCT CASE WHEN transfer_id IS NOT NULL THEN 't:' || transfer_id
                                   ELSE 's:' || event_type || ':' || subject_kind || ':' || COALESCE(subject_id, '') END
                                 FROM r
                                 WHERE (severity = 'error'
                                        OR event_type IN ('input.requested', 'transfer.input_required')
                                        OR (event_type = 'recovery.decided' AND outcome = 'wait_for_operator'))
                                   AND (transfer_id IS NULL
                                        OR (transfer_id NOT IN (SELECT transfer_id FROM failed)
                                            AND NOT (transfer_id IN (SELECT transfer_id FROM completed)
                                                     AND category IN ({healed}))))))
            AS attention,
          COALESCE((SELECT MAX(id) FROM r), ?) AS through""", (int(since), int(since)))
    return {key: int(row[key] or 0) for key in ("completed", "failed", "attention", "through")}


async def recorded_count(db) -> int:
    """Every committed journal record -- the whole retained history, not a
    page, a search, the index watermark or one transfer's share. One scan of
    the narrowest covering index (about 5 ms at a million records, measured);
    read on demand, never cached."""
    row = await db.fetchone("SELECT COUNT(*) AS n FROM event_journal")
    return int(row["n"]) if row else 0


async def severity_counts(db, since: float | None) -> dict[str, int]:
    """Journal events per severity, optionally since an instant (Statistics)."""
    if since is None:
        rows = await db.fetchall("SELECT severity, COUNT(*) AS n FROM event_journal GROUP BY severity")
    else:
        rows = await db.fetchall("""SELECT severity, COUNT(*) AS n FROM event_journal
            WHERE id >= COALESCE((SELECT id FROM event_journal WHERE occurred_at >= ? ORDER BY occurred_at LIMIT 1),
                                 9223372036854775807) GROUP BY severity""", (float(since),))
    return {str(row["severity"]): int(row["n"]) for row in rows}
