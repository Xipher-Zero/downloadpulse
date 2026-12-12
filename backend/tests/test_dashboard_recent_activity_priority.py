"""Dashboard Download Activity's order (``order=activity``; Tyler second
pass, C01/C02): operational activity first. The transfers actively
downloading -- their EFFECTIVE presentation, never raw status -- come first in
their relative queue order, then every other queue member in queue order
(Failed, Paused and Queued alike keep their relative queue places), then the
settled history. Selected BEFORE the list's limit, so a download running far
down the queue still reaches a bounded Dashboard.

Real-SQLite coverage (never a mocked connection), following
test_operational_downloads_real_sql_performance.py: seeds the queue, drives
the real ``list_operational_torrents``, and proves (B01) that candidates the
owner presents otherwise -- running downloads under a real recovery claim --
can never exhaust the selection, and (B02) that the candidate search seeks
the downloading facts by index, never scanning the history: its statements
depend only on those facts, apart from the plain queue page and total the
Dashboard always read.
"""
from __future__ import annotations

from transfers import downloads_read_model

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

import api.operational_downloads as downloads
import db.database as database
from test_operational_downloads_projection import _ExplodingRepository, _tracking_db


def _seed(db_path: Path, rows, *, paused=()) -> None:
    """``rows``: (id, status, created_at) or (id, status, created_at, priority)
    tuples; ``paused``: transfers holding a durable pause intent."""
    conn = sqlite3.connect(db_path)
    try:
        for row in rows:
            tid, status, created_at, priority = (*row, 0) if len(row) == 3 else row
            conn.execute(
                "INSERT INTO torrents(id,hash,name,status,source,progress,created_at,completed_at,priority) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (tid, f"hash-{tid}", f"Transfer {tid}", status, "magnet", 0.0, created_at,
                 created_at if status == "completed" else None, priority),
            )
        for tid in paused:
            conn.execute("INSERT INTO transfer_pause_intents(torrent_id, paused) VALUES(?, 1)", (tid,))
        conn.commit()
    finally:
        conn.close()


@pytest_asyncio.fixture
async def activity_db(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    await database.init_db()
    return db_path


def _application():
    return SimpleNamespace(repository=_ExplodingRepository(), definitions=[])


async def _activity(limit):
    return await downloads.list_operational_torrents(
        status=None, search=None, limit=limit, offset=0, order="activity", application=_application(),
    )


@pytest.mark.asyncio
async def test_running_download_far_down_the_queue_reaches_the_bounded_dashboard(activity_db):
    # Thirty higher-priority inactive queue members (pending, paused, failed)
    # ahead of two running downloads, and history: the old Dashboard page of 5
    # (queue order) never reached the running ones.
    inactive = ("pending", "paused", "error")
    rows = [(i, inactive[i % 3], f"2026-01-{(i % 27) + 1:02d}T00:00:00", 10) for i in range(1, 31)]
    rows += [(98, "downloading", "2026-02-01T00:00:00", 5), (99, "downloading", "2026-02-02T00:00:00", 0)]
    rows += [(200 + i, "completed", f"2026-03-{i + 1:02d}T00:00:00") for i in range(5)]
    _seed(activity_db, rows)

    queue_page = await downloads.list_operational_torrents(
        status=None, search=None, limit=5, offset=0, order="queue", application=_application(),
    )
    assert not {98, 99} & {item["id"] for item in queue_page["items"]}

    items = (await _activity(5))["items"]
    # Running first, in their relative queue order; then the queue in its order.
    assert [item["id"] for item in items] == [98, 99, 1, 2, 3]
    assert [item["presentation_status"] for item in items[:2]] == ["downloading", "downloading"]


@pytest.mark.asyncio
async def test_a_paused_higher_priority_transfer_falls_below_a_running_one(activity_db):
    # Raw status downloading, but its pause intent makes it effectively Paused:
    # the effective presentation decides, never the raw status.
    _seed(activity_db, [(1, "downloading", "2026-06-01T00:00:00", 10),
                        (2, "downloading", "2026-06-02T00:00:00", 0)], paused=(1,))
    items = (await _activity(10))["items"]
    assert [(item["id"], item["presentation_status"]) for item in items] == [(2, "downloading"), (1, "paused")]


@pytest.mark.asyncio
async def test_failed_never_outranks_running_and_keeps_its_queue_place_among_inactive(activity_db):
    _seed(activity_db, [
        (1, "error", "2026-06-05T00:00:00", 10),        # failed, first in the queue
        (2, "queued", "2026-06-04T00:00:00", 5),
        (3, "downloading", "2026-06-01T00:00:00", 0),   # running, last in the queue
        (4, "completed", "2026-06-09T00:00:00", 20),    # history, whatever its priority
        (5, "cancelled", "2026-06-08T00:00:00", 20),
    ])
    items = (await _activity(10))["items"]
    assert [item["id"] for item in items] == [3, 1, 2, 4, 5]
    assert items[1]["presentation_status"] == "failed"


@pytest.mark.asyncio
async def test_without_running_downloads_the_order_is_the_queue_order(activity_db):
    _seed(activity_db, [
        (1, "pending", "2026-06-01T00:00:00", 0),
        (2, "paused", "2026-06-02T00:00:00", 3),
        (3, "error", "2026-06-03T00:00:00", 1),
        (4, "completed", "2026-06-04T00:00:00", 9),
    ])
    activity = [item["id"] for item in (await _activity(10))["items"]]
    queue = [item["id"] for item in (await downloads.list_operational_torrents(
        status=None, search=None, limit=10, offset=0, order="queue", application=_application()))["items"]]
    assert activity == queue == [2, 3, 1, 4]


@pytest.mark.asyncio
async def test_activity_order_changes_no_queue_place(activity_db):
    _seed(activity_db, [(1, "pending", "2026-06-01T00:00:00", 4), (2, "downloading", "2026-06-02T00:00:00", 0)])
    items = (await _activity(10))["items"]
    # The rows show their real queue places; the projection reorders, it never re-ranks.
    assert [(item["id"], item["queue_position"]) for item in items] == [(2, 2), (1, 1)]
    conn = sqlite3.connect(activity_db)
    try:
        assert conn.execute("SELECT id, priority FROM torrents ORDER BY id").fetchall() == [(1, 4), (2, 0)]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_default_downloads_ordering_and_shape_unchanged_when_order_omitted(activity_db):
    rows = [(1, "downloading", "2026-01-01T00:00:00")]
    rows += [(100 + i, "completed", f"2026-06-{i + 1:02d}T00:00:00") for i in range(9)]
    _seed(activity_db, rows)

    async with _tracking_db() as tracker:
        result = await downloads.list_operational_torrents(
            status=None, search=None, limit=5, offset=0, application=_application(),
        )
    assert [item["id"] for item in result["items"]] == [108, 107, 106, 105, 104]
    assert [kind for kind, _sql in tracker.calls] == ["fetchall", "fetchone"]


@pytest.mark.asyncio
async def test_activity_mode_does_not_engage_with_explicit_status_or_offset(activity_db):
    rows = [(1, "downloading", "2026-01-01T00:00:00")]
    rows += [(100 + i, "completed", f"2026-06-{i + 1:02d}T00:00:00") for i in range(9)]
    _seed(activity_db, rows)

    # Explicit status filter: activity mode is meaningless, falls through.
    filtered = await downloads.list_operational_torrents(
        status="completed", search=None, limit=5, offset=0, order="activity", application=_application(),
    )
    assert 1 not in [item["id"] for item in filtered["items"]]

    # Nonzero offset: falls through to ordinary paginated behavior.
    paged = await downloads.list_operational_torrents(
        status=None, search=None, limit=5, offset=5, order="activity", application=_application(),
    )
    assert [item["id"] for item in paged["items"]] == [103, 102, 101, 100, 1]


def _seed_running(db_path: Path, transfers) -> dict[int, int]:
    """Running transfers as a dispatched download really is: the transfer
    and its one canonical (request-bound) artifact both durably
    ``downloading``. ``transfers``: ``(id, priority)``. Returns each
    transfer's artifact id."""
    conn = sqlite3.connect(db_path)
    artifacts = {}
    try:
        for tid, priority in transfers:
            conn.execute(
                "INSERT INTO torrents(id,hash,name,status,source,progress,created_at,priority) VALUES(?,?,?,?,?,?,?,?)",
                (tid, f"hash-{tid}", f"Transfer {tid}", "downloading", "direct_link", 0.0, "2026-06-01T00:00:00", priority))
            conn.execute(
                "INSERT INTO transfer_requests(id,transfer_id,parent_id,ordinal,payload,state) VALUES(?,?,NULL,0,?,?)",
                (f"req-{tid}", tid, "{}", "resolved"))
            cursor = conn.execute(
                "INSERT INTO download_files(torrent_id,filename,status,request_id) VALUES(?,?,?,?)",
                (tid, f"file-{tid}.bin", "downloading", f"req-{tid}"))
            artifacts[tid] = cursor.lastrowid
        conn.commit()
    finally:
        conn.close()
    return artifacts


async def _claim_for_recovery(artifact_ids) -> None:
    """The recovery override a running download really carries while the
    engine recovers it (``TransferEngine.recover_artifact``): a current
    durable recovery claim, written by the real production owner
    (``recovery_repository.TransferRepository.claim_recovery``), which leaves
    the artifact ``downloading``. The one presentation owner then presents
    it ``recovering``, not ``downloading``."""
    import time
    from transfers.recovery_execution import RecoveryTrigger
    from transfers.recovery_repository import TransferRepository
    repository = TransferRepository()
    for artifact_id in artifact_ids:
        claim = await repository.claim_recovery(artifact_id, RecoveryTrigger.EXECUTOR_RECOVERY, time.time())
        assert claim is not None


@pytest.mark.asyncio
async def test_recovering_candidates_never_exhaust_the_actively_downloading_selection(activity_db):
    # Eight higher-priority running downloads the engine is recovering (raw
    # status downloading, artifact downloading, a current recovery claim: the
    # owner presents them Recovering), then two genuinely downloading ones at
    # the bottom of the queue. With a page of 3, the recovering ones fill the
    # whole queue-order page AND more than 2 x limit of the may-download
    # candidates: the downloading ones must still lead.
    artifacts = _seed_running(activity_db, [(tid, 10) for tid in range(1, 9)] + [(50, 0), (51, 0)])
    await _claim_for_recovery([artifacts[tid] for tid in range(1, 9)])

    items = (await _activity(3))["items"]

    assert [(item["id"], item["presentation_status"]) for item in items] == [
        (50, "downloading"), (51, "downloading"), (1, "recovering")]
    # And every row is presented exactly as the plain queue page presents it.
    queue = {item["id"]: item["presentation_status"] for item in (await downloads.list_operational_torrents(
        status=None, search=None, limit=20, offset=0, order="queue", application=_application()))["items"]}
    assert all(queue[item["id"]] == item["presentation_status"] for item in items)


@pytest.mark.asyncio
async def test_the_selection_stops_once_limit_downloading_rows_are_held(activity_db):
    # Ten genuinely downloading transfers: the page of 3 is already all
    # downloading, so no candidate is read at all.
    _seed_running(activity_db, [(tid, 0) for tid in range(1, 11)])
    async with _tracking_db() as tracker:
        items = (await _activity(3))["items"]
    assert [item["id"] for item in items] == [1, 2, 3]
    assert not [sql for _kind, sql in tracker.calls if "WITH downloading AS" in sql]


def _explain(db_path: Path, sql: str, params) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return "\n".join(str(row[-1]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_downloading_candidates_seek_the_downloading_facts_and_never_scan_the_history(activity_db):
    """DATABASE work of the candidate search (B02): every statement starts
    from the rows actually ``downloading`` -- an index seek on
    ``torrents(status, ...)`` and on ``download_files(status, ...)`` -- and
    never scans ``torrents`` (whose rows are mostly settled history) or
    ``download_files``, from the top or from a keyset position."""
    rows = [(5000 + i, "completed", f"2026-03-{(i % 27) + 1:02d}T00:00:00") for i in range(2000)]
    _seed(activity_db, rows)
    _seed_running(activity_db, [(1, 0), (2, 0)])
    sql = downloads_read_model._ACTIVITY_DOWNLOADING_SQL
    first = _explain(activity_db, sql.format(after=""), [10])
    keyset = _explain(activity_db, sql.format(
        after="AND (COALESCE(t.priority, 0) < ? OR (COALESCE(t.priority, 0) = ? AND t.id > ?))"), [0, 0, 1, 10])
    for plan in (first, keyset):
        assert "SEARCH t USING" in plan and "(status=?)" in plan
        assert "SEARCH f USING" in plan
        assert "SCAN t\n" not in plan + "\n" and "SCAN f\n" not in plan + "\n"
        # The joined transfer is found by its primary key, never scanned.
        assert "USING INTEGER PRIMARY KEY (rowid=?)" in plan


@pytest.mark.asyncio
async def test_activity_database_work_is_independent_of_history_size(activity_db):
    """The statements Download Activity issues: the queue-order page and its
    total -- exactly the statements of the plain queue page the Dashboard
    issued before (their own cost is that page's, unchanged) -- plus the
    candidate search, whose statement count depends only on the downloading
    facts, never on the settled history."""
    _seed_running(activity_db, [(1, 0), (2, -1)])
    _seed(activity_db, [(100 + i, "pending", "2026-02-01T00:00:00", 5) for i in range(4)])

    async def statements(order):
        async with _tracking_db() as tracker:
            result = await downloads.list_operational_torrents(
                status=None, search=None, limit=3, offset=0, order=order, application=_application())
        return [(kind, "candidates" if "WITH downloading AS" in sql else "page" if "FROM (VALUES" in sql else "queue")
                for kind, sql in tracker.calls], [item["id"] for item in result["items"]]

    small_activity, small_items = await statements("activity")
    small_queue, _ = await statements("queue")
    _seed(activity_db, [(5000 + i, "completed", f"2026-03-{(i % 27) + 1:02d}T00:00:00") for i in range(3000)])
    big_activity, big_items = await statements("activity")

    assert small_items == big_items == [1, 2, 100]
    assert small_activity == big_activity
    # The queue page and its total, then one candidate statement (fewer than
    # ``limit`` candidates: none remain), then the one projection of the two found.
    assert small_activity[:len(small_queue)] == small_queue
    assert small_activity[len(small_queue):] == [("fetchall", "candidates"), ("fetchall", "page")]


@pytest.mark.asyncio
async def test_candidate_rounds_grow_only_with_the_downloading_facts_not_the_history(activity_db):
    # 7 recovering downloads ahead of 1 downloading one, page of 2: the search
    # reads candidates 2 at a time in queue order until it holds 2 downloading
    # rows or none remain -- 4 full rounds (2+2+2+2 of 8) and the empty one
    # that says none remain, each with at most one projection of at most 2
    # fresh rows. History adds none.
    artifacts = _seed_running(activity_db, [(tid, 10) for tid in range(1, 8)] + [(50, 0)])
    await _claim_for_recovery([artifacts[tid] for tid in range(1, 8)])
    _seed(activity_db, [(5000 + i, "completed", f"2026-03-{(i % 27) + 1:02d}T00:00:00") for i in range(2000)])
    async with _tracking_db() as tracker:
        items = (await _activity(2))["items"]
    assert [item["id"] for item in items] == [50, 1]
    candidates = [sql for _kind, sql in tracker.calls if "WITH downloading AS" in sql]
    projections = [sql for _kind, sql in tracker.calls if "FROM (VALUES" in sql]
    assert len(candidates) == 5
    # The first round's two candidates are already on the page: no projection.
    assert len(projections) == 3


def _work(db_path: Path, sql: str) -> tuple[int, int]:
    """(SQLite virtual-machine steps, rows) of one statement: the database
    work itself, not a statement count."""
    conn = sqlite3.connect(db_path)
    try:
        steps = [0]
        conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
        rows = conn.execute(sql).fetchall()
        return steps[0], len(rows)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_each_candidate_projection_does_the_same_database_work_whatever_the_history(activity_db):
    """The COMPLETE additional path (B02): every candidate projection --
    the whole ``downloads_page(ids=...)`` statement, its queue rank included --
    seeks what it reads. Its plan never scans ``torrents`` or
    ``download_files``, and its virtual-machine work is identical with 3000
    more settled transfers: the rank seeks the queue members and never
    materializes a window over the history. Statements, returned rows and
    work are each pinned."""
    artifacts = _seed_running(activity_db, [(tid, 10) for tid in range(1, 4)] + [(50, 0)])
    await _claim_for_recovery([artifacts[tid] for tid in range(1, 4)])

    async def projections():
        async with _tracking_db() as tracker:
            items = (await _activity(2))["items"]
        assert [(item["id"], item["presentation_status"], item["queue_position"]) for item in items] == [
            (50, "downloading", 4), (1, "recovering", 1)]
        return [sql for _kind, sql in tracker.calls if "FROM (VALUES" in sql]

    small = await projections()
    work_without_history = [_work(activity_db, sql) for sql in small]
    _seed(activity_db, [(5000 + i, "completed", f"2026-03-{(i % 27) + 1:02d}T00:00:00", 20) for i in range(3000)]
          + [(9000 + i, "cancelled", "2026-04-01T00:00:00", 30) for i in range(500)])
    big = await projections()

    # Statements: one projection either way, the same statement.
    assert len(small) == len(big) == 1 and big == small
    # Rows: the two fresh candidates, nothing more.
    # Work: identical, step for step, with 3500 settled transfers more.
    assert [_work(activity_db, sql) for sql in big] == work_without_history
    assert work_without_history[0][1] == 2
    plan = _explain(activity_db, big[0], [])
    assert "SEARCH torrents USING COVERING INDEX idx_torrents_status_priority" in plan
    assert "SCAN torrents" not in plan and "SCAN t\n" not in plan + "\n" and "SCAN f\n" not in plan + "\n"


def test_the_seekable_queue_membership_selects_exactly_the_queue_members(tmp_path):
    """``QUEUE_MEMBER_SEEK_SQL`` is the canonical ``QUEUE_MEMBER_SQL`` written
    as ranges: over every status the code writes, values sorting between and
    around the excluded ones, and NULL, both select the same rows."""
    from transfers.read_models import QUEUE_MEMBER_SEEK_SQL, QUEUE_MEMBER_SQL
    conn = sqlite3.connect(tmp_path / "m.db")
    statuses = ["completed", "consolidated", "deleted", "cancelled", "pending", "queued", "downloading",
                "paused", "error", "failed", "resolving", "recovery_wait", "", "a", "cancelledx", "completez",
                "consolidatedz", "d", "deletedz", "zzz", "Completed", None]
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, status TEXT)")
    conn.executemany("INSERT INTO t(status) VALUES (?)", [(s,) for s in statuses])
    seek = conn.execute(f"SELECT id FROM t WHERE {QUEUE_MEMBER_SEEK_SQL} ORDER BY id").fetchall()
    canonical = conn.execute(f"SELECT id FROM t WHERE {QUEUE_MEMBER_SQL} ORDER BY id").fetchall()
    assert seek == canonical and len(canonical) == len(statuses) - 5
