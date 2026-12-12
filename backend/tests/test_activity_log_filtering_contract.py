"""Activity Log retrieval over the durable event journal (GET /api/events).

Real temporary SQLite databases and the real FTS5 runtime: navigation across
the whole history, filters applied before the page limit, cursor stability
under concurrent inserts, literal search semantics, and truthful search
completeness when the derived index lags, breaks or is unsupported.
"""
from __future__ import annotations

import re
import sqlite3

import pytest
import pytest_asyncio
from fastapi import HTTPException

import api.operational_downloads as activity_routes
from core import search_contract
from db import database, event_journal
from db.event_journal import JournalEvent
from fake_integrations import distinct_content
from test_candidate_provenance_consolidation import p2  # noqa: F401 -- the real-engine fixture


@pytest_asyncio.fixture
async def journal_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "journal.sqlite")
    await database.init_db()
    return database


async def _record(events) -> None:
    async with database.get_db() as db:
        for event in events:
            await event_journal.record(db, event)
        await db.commit()


def _event(index: int, *, category="transfer", severity="info", message=None, transfer_id=None,
           related=None, name=None, detail=None) -> JournalEvent:
    return JournalEvent(category, f"{category}.synthetic", severity, message or f"Synthetic event {index}",
                        "synthetic", subject_id=index, transfer_id=transfer_id, related_transfer_id=related,
                        subject_name=name, detail=detail)


async def _index_all() -> None:
    while await event_journal.catch_up():
        pass


async def _page(**query):
    query.setdefault("level", None)
    query.setdefault("category", None)
    query.setdefault("timeframe", "all")
    query.setdefault("limit", event_journal.DEFAULT_PAGE_SIZE)
    query.setdefault("before", None)
    query.setdefault("snapshot", None)
    query.setdefault("search", None)
    query.setdefault("after", None)
    query.setdefault("last", False)
    query.setdefault("window_start", None)
    query.setdefault("transfer", None)
    query.setdefault("view", "events")
    return await activity_routes.list_activity_events(**query)


@pytest.mark.asyncio
async def test_cursor_walks_the_whole_history_beyond_500_and_ignores_events_recorded_meanwhile(journal_db):
    await _record(_event(index) for index in range(1, 1201))
    first = await _page(limit=250)
    assert [item["id"] for item in first["items"]] == list(range(1200, 950, -1))
    assert first["has_more"] and first["next_before"] == 951 and first["snapshot"] == 1200

    # Arrivals during the investigation never shift, duplicate or skip a page.
    await _record(_event(index) for index in range(1201, 1251))
    seen = [item["id"] for item in first["items"]]
    page, before = first, first["next_before"]
    while page["has_more"]:
        page = await _page(limit=250, before=before, snapshot=first["snapshot"])
        assert page["snapshot"] == 1200 and page["newer_available"] is True
        seen.extend(item["id"] for item in page["items"])
        before = page["next_before"]
    assert seen == list(range(1200, 0, -1))
    assert page["next_before"] is None and len(seen) == len(set(seen))

    # A new investigation (no snapshot) starts at the newest event.
    assert (await _page(limit=50))["items"][0]["id"] == 1250


@pytest.mark.asyncio
async def test_filters_compose_and_apply_before_the_page_limit(journal_db):
    events = []
    for index in range(1, 901):
        category = ("routing", "execution", "transfer")[index % 3]
        severity = ("info", "warning", "error")[index % 5 % 3]
        events.append(_event(index, category=category, severity=severity))
    await _record(events)
    expected = [index for index in range(900, 0, -1) if index % 3 == 0 and index % 5 % 3 == 2]
    result = await _page(category="routing", level="error", limit=50)
    assert [item["id"] for item in result["items"]] == expected[:50]
    assert result["has_more"] is (len(expected) > 50)
    # The legacy "warn" alias still selects warnings.
    warnings = await _page(level="warn", limit=250)
    assert warnings["items"] and {item["severity"] for item in warnings["items"]} == {"warning"}
    # A time window that ends before every event finds none; one that covers all keeps them.
    async with database.get_db() as db:
        await db.execute("UPDATE event_journal SET occurred_at = occurred_at - 90000 WHERE id <= 600")
        await db.commit()
    recent = await _page(timeframe="24h", limit=250)
    assert [item["id"] for item in recent["items"]] == list(range(900, 650, -1)) and recent["has_more"]
    last = await _page(timeframe="24h", limit=250, before=651, snapshot=recent["snapshot"])
    assert [item["id"] for item in last["items"]] == list(range(650, 600, -1)) and not last["has_more"]
    assert (await _page(timeframe="72h", limit=250))["items"][-1]["id"] == 651
    assert (await _page(timeframe="72h", limit=250, before=651))["items"][0]["id"] == 650


@pytest.mark.asyncio
async def test_search_is_literal_case_insensitive_substring_plus_exact_transfer_id(journal_db):
    await _record([
        _event(1, message="Route failed: Rate limited", name="Ubuntu-24.04_[x86]".lower(), transfer_id=7),
        _event(2, message="File completed", detail='Release "v2.0 final" 100%_literal', transfer_id=8),
        _event(3, message="Collection member ownership converged", transfer_id=9, related=7),
        _event(4, message="Transfer 77 accepted", transfer_id=77),
    ])
    await _index_all()

    async def ids(search):
        return [item["id"] for item in (await _page(search=search))["items"]]

    assert await ids("RATE LIMIT") == [1]                 # case-insensitive substring
    assert await ids("untu-24.04_[X86") == [1]           # partial name with punctuation
    assert await ids('"v2.0 final"') == [2]              # quotes and spaces are literal text
    assert await ids("100%_lit") == [2]                  # SQL wildcards are literal
    assert await ids("#7") == [3, 1]                     # exact transfer id, as subject or related
    assert await ids("7") == [3, 1]                      # a short number is the id alone
    assert await ids("77") == [4]
    assert await ids("nothing like this") == []
    with pytest.raises(HTTPException) as short:
        await _page(search="ab")
    assert short.value.status_code == 400


@pytest.mark.asyncio
async def test_search_reports_index_lag_and_becomes_complete_once_caught_up(journal_db):
    await _record(_event(index, message=f"needle {index}") for index in range(1, 2 * event_journal.INDEX_BATCH + 101))
    async with database.get_db() as db:
        lagging = await event_journal.page(db, limit=10, before=None, snapshot=None, category=None, severity=None,
                                           since=None, search=search_contract.plan("needle"))
    assert (lagging["search"]["status"], lagging["search"]["pending"], lagging["search"]["finality"]) == (
        "index_incomplete", event_journal.INDEX_BATCH + 1, "unproven")
    assert lagging["items"] == []  # nothing is indexed yet, and the result says so
    # A search indexes one bounded batch first; the rest is still reported.
    partial = await _page(search="needle")
    assert partial["search"]["status"] == "index_incomplete" and partial["search"]["pending"] > 0
    await _index_all()
    complete = await _page(search="needle", limit=50)
    assert (complete["search"]["status"], complete["search"]["pending"], complete["search"]["finality"]) == (
        "complete", 0, "bounded")
    assert complete["items"][0]["id"] == 2 * event_journal.INDEX_BATCH + 100


@pytest.mark.asyncio
async def test_a_corrupt_index_is_detected_dropped_and_rebuilt_without_touching_the_journal(journal_db):
    await _record(_event(index, message=f"alpha {index}") for index in range(1, 3001))
    await _index_all()
    conn = sqlite3.connect(database.DB_PATH)
    try:
        conn.execute("UPDATE event_journal_fts_data SET block=zeroblob(length(block)) WHERE id > 10 AND id % 3 = 0")
        conn.commit()
    finally:
        conn.close()
    assert await event_journal.verify_index() is False
    rebuilding = await _page(search="alpha", limit=50)
    assert rebuilding["search"]["status"] == "index_incomplete"
    await _index_all()
    assert await event_journal.verify_index() is True
    rebuilt = await _page(search="alpha", limit=50)
    assert rebuilt["search"]["status"] == "complete" and rebuilt["items"][0]["id"] == 3000
    async with database.get_db() as db:
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM event_journal"))["n"] == 3000


@pytest.mark.asyncio
async def test_without_fts5_the_journal_boots_and_text_search_is_truthfully_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "no-fts.sqlite")
    monkeypatch.setattr(event_journal, "fts_supported", lambda: False)
    await database.init_db()
    await _record([_event(1, message="plain text", transfer_id=555), _event(2, message="other")])
    assert await event_journal.catch_up() == 0
    async with database.get_db() as db:
        assert await db.fetchone("SELECT 1 FROM sqlite_master WHERE name='event_journal_fts'") is None
    assert [item["id"] for item in (await _page())["items"]] == [2, 1]
    with pytest.raises(HTTPException) as unavailable:
        await _page(search="plain")
    assert unavailable.value.status_code == 503 and unavailable.value.detail["code"] == "search_unavailable"
    # A bare number's transfer id still answers, and says its text half could not run.
    by_id = await _page(search="555")
    assert [item["id"] for item in by_id["items"]] == [1]
    assert (by_id["search"]["mode"], by_id["search"]["status"], by_id["search"]["finality"]) == (
        "id_or_text", "unavailable", "unproven")
    # An exact #ID has no text half: its answer is complete.
    assert (await _page(search="#555"))["search"]["status"] == "complete"


@pytest.mark.asyncio
async def test_secrets_are_removed_before_storage_so_neither_rows_nor_the_index_hold_them(journal_db):
    await _record([JournalEvent(
        "routing", "routing.route_failed", "warning",
        "Route failed for https://host.example/file?token=s3cretvalue", "route_attempt",
        subject_name="https://user:hunter2pass@host.example/x.bin",
        detail="Authorization: Bearer abc.def.ghi password=hunter2pass")])
    await _index_all()
    async with database.get_db() as db:
        row = await db.fetchone("SELECT * FROM event_journal")
    stored = " ".join(str(value) for value in row.values())
    for secret in ("s3cretvalue", "hunter2pass", "abc.def.ghi", "https://"):
        assert secret not in stored
        if len(secret) >= 3:
            assert (await _page(search=secret))["items"] == []


@pytest.mark.asyncio
async def test_query_plans_are_indexed_for_every_filter_shape(journal_db):
    await _record(_event(index, category="routing" if index % 2 else "execution") for index in range(1, 201))
    plans = {}
    shapes = {
        "unfiltered": ("j.id <= ?", [999]),
        "category": ("j.id <= ? AND j.category = ?", [999, "routing"]),
        "severity": ("j.id <= ? AND j.severity = ?", [999, "error"]),
        "category+severity": ("j.id <= ? AND j.category = ? AND j.severity = ?", [999, "routing", "error"]),
        "transfer": ("j.id <= ? AND (j.transfer_id = ? OR j.related_transfer_id = ?)", [999, 5, 5]),
        "transfer+text": ("j.id <= ? AND (j.transfer_id = ? OR j.related_transfer_id = ? OR j.id IN "
                          "(SELECT rowid FROM event_journal_fts WHERE event_journal_fts MATCH ? AND rowid <= ?))",
                          [999, 5, 5, '"abc"', 999]),
    }
    # Text search is driven by the index, newest match first, the other filters
    # checked per match: it stops at the page instead of collecting every match.
    text_shapes = {
        "search": ("", []),
        "search+category+severity": (" AND j.category = ? AND j.severity = ?", ["routing", "error"]),
    }
    conn = sqlite3.connect(database.DB_PATH)
    try:
        for name, (where, params) in shapes.items():
            plan = " | ".join(row[3] for row in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT j.id FROM event_journal j WHERE {where} ORDER BY j.id DESC LIMIT 101",
                params))
            plans[name] = plan
            # Exact-transfer search (alone, or with text) unions index seeks and
            # orders only what they found; every other shape walks an index in
            # navigation order and stops at the limit.
            if not name.startswith("transfer"):
                assert "USE TEMP B-TREE" not in plan, (name, plan)
            assert "SCAN j " not in plan + " ", (name, plan)
        for name, (extra, params) in text_shapes.items():
            plan = " | ".join(row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT j.id FROM event_journal_fts f CROSS JOIN event_journal j ON j.id = f.rowid "
                f"WHERE f.event_journal_fts MATCH ? AND f.rowid <= ?{extra} ORDER BY f.rowid DESC LIMIT 101",
                ['"abc"', 999, *params]))
            plans[name] = plan
            assert plan.startswith("SCAN f VIRTUAL TABLE"), (name, plan)
            assert "SEARCH j USING INTEGER PRIMARY KEY" in plan, (name, plan)
            assert "TEMP B-TREE" not in plan and "LIST SUBQUERY" not in plan, (name, plan)
    finally:
        conn.close()
    assert "idx_event_journal_category" in plans["category"]
    assert "idx_event_journal_severity" in plans["severity"]
    assert "idx_event_journal_category_severity" in plans["category+severity"]
    assert "idx_event_journal_transfer" in plans["transfer"] and "idx_event_journal_related" in plans["transfer"]
    print("\n".join(f"{name}: {plan}" for name, plan in plans.items()))


@pytest.mark.asyncio
async def test_recorded_count_is_every_committed_journal_record_and_nothing_else(journal_db):
    assert await activity_routes.count_activity_events() == {"recorded": 0}
    await _record(_event(index, category="routing" if index % 2 else "transfer", transfer_id=index % 7)
                  for index in range(1, 1301))
    async with database.get_db() as db:
        # Legacy rows are not the journal ...
        await db.execute("INSERT INTO events(torrent_id,level,message) VALUES(NULL,'info','legacy row')")
        await db.commit()
        # ... and an uncommitted record is not one.
        await event_journal.record(db, _event(9999))
        await db.rollback()
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM events"))["n"] == 1
    # Not the index watermark (nothing indexed yet), a page, a filter or one transfer's share.
    assert await activity_routes.count_activity_events() == {"recorded": 1300}
    await _index_all()
    assert (await _page(category="routing", limit=50))["has_more"] is True
    assert await activity_routes.count_activity_events() == {"recorded": 1300}


async def _forward_pages(**query):
    """Every page of one frozen investigation, walked Next by Next."""
    page = await _page(**query)
    pages = [[item["id"] for item in page["items"]]]
    while page["has_more"]:
        page = await _page(**query, before=page["next_before"], snapshot=page["snapshot"])
        pages.append([item["id"] for item in page["items"]])
    return pages, page["snapshot"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [{}, {"category": "routing"}, {"search": "needle"}])
async def test_last_is_the_forward_partitions_remainder_and_previous_walks_it_back(journal_db, query):
    """Last is the final page of exactly the partition Next walks -- the
    remainder, not the oldest ``limit`` rows -- with its page number from one
    count of the frozen, filtered snapshot; Previous walks back page by page
    with no overlap or gap, and events recorded meanwhile change nothing."""
    await _record(_event(index, category="routing" if index % 3 else "transfer", message=f"needle {index}")
                  for index in range(1, 1202))
    await _index_all()
    pages, snapshot = await _forward_pages(limit=100, **query)
    assert len(pages[-1]) not in (0, 100)                     # a genuine remainder
    await _record(_event(index, category="routing", message=f"needle {index}") for index in range(1202, 1252))
    await _index_all()

    last = await _page(limit=100, snapshot=snapshot, last=True, **query)
    assert last["snapshot"] == snapshot and last["page"] == len(pages)
    assert [item["id"] for item in last["items"]] == pages[-1]
    assert last["has_more"] is False and last["next_before"] is None and last["has_newer"] is True

    walked, page = [[item["id"] for item in last["items"]]], last
    while page["has_newer"]:
        page = await _page(limit=100, snapshot=snapshot, after=page["items"][0]["id"], **query)
        walked.insert(0, [item["id"] for item in page["items"]])
        # Next from any page reached this way continues the same partition.
        assert page["has_more"] and page["next_before"] == page["items"][-1]["id"]
        # Pages after this one: len(walked) - 1; Last shows only for two or more.
        assert page["more_after_next"] is (len(walked) >= 3)
    assert walked == pages


@pytest.mark.asyncio
async def test_more_after_next_tells_whether_a_page_beyond_the_next_exists(journal_db):
    await _record(_event(index) for index in range(1, 251))
    first = await _page(limit=100)
    assert first["has_more"] and first["more_after_next"] is True        # 100 + 100 + 50
    second = await _page(limit=100, before=first["next_before"], snapshot=first["snapshot"])
    assert second["has_more"] and second["more_after_next"] is False     # the next page is the last
    third = await _page(limit=100, before=second["next_before"], snapshot=first["snapshot"])
    assert not third["has_more"] and third["more_after_next"] is False


@pytest.mark.asyncio
async def test_last_is_refused_truthfully_when_it_cannot_be_proven(journal_db, monkeypatch):
    # More than two search batches behind, so each search's own catch-up leaves a lag.
    await _record(_event(index, message=f"needle {index}") for index in range(1, 3 * event_journal.INDEX_BATCH + 301))
    first = await _page(search="needle", limit=50)
    assert first["search"]["status"] == "index_incomplete"
    # An index still catching up cannot say which page is last.
    with pytest.raises(HTTPException) as lagging:
        await _page(search="needle", limit=50, snapshot=first["snapshot"], last=True)
    assert lagging.value.status_code == 409 and lagging.value.detail["code"] == "last_page_unavailable"
    await _index_all()
    assert (await _page(search="needle", limit=50, snapshot=first["snapshot"], last=True))["page"] > 1
    # A match set beyond the count bound is never counted past it.
    monkeypatch.setattr(event_journal, "LAST_PAGE_COUNT_LIMIT", 100)
    with pytest.raises(HTTPException) as bounded:
        await _page(limit=50, snapshot=first["snapshot"], last=True)
    assert bounded.value.status_code == 409 and "too large" in bounded.value.detail["message"]
    # Cursors are one direction at a time.
    for conflicting in ({"before": 10, "after": 5}, {"last": True, "before": 10}, {"last": True, "after": 5}):
        with pytest.raises(HTTPException) as invalid:
            await _page(limit=50, snapshot=first["snapshot"], **conflicting)
        assert invalid.value.status_code == 400


@pytest.mark.asyncio
async def test_last_and_previous_query_plans_are_bounded_and_indexed(journal_db):
    await _record(_event(index, category="routing" if index % 2 else "execution") for index in range(1, 201))
    conn = sqlite3.connect(database.DB_PATH)
    try:
        shapes = {
            "after": ("SELECT j.id FROM event_journal j WHERE j.id <= ? AND j.id > ? ORDER BY j.id ASC LIMIT 101",
                      [999, 5]),
            "after+category": ("SELECT j.id FROM event_journal j WHERE j.id <= ? AND j.id > ? AND j.category = ? "
                               "ORDER BY j.id ASC LIMIT 101", [999, 5, "routing"]),
            "after+search": ("SELECT j.id FROM event_journal_fts f CROSS JOIN event_journal j ON j.id = f.rowid "
                             "WHERE f.event_journal_fts MATCH ? AND f.rowid <= ? AND f.rowid > ? "
                             "ORDER BY f.rowid ASC LIMIT 101", ['"abc"', 999, 5]),
            "bounded count": ("SELECT COUNT(*) FROM (SELECT 1 FROM event_journal j WHERE j.id <= ? AND j.category = ? "
                              "LIMIT 1001)", [999, "routing"]),
        }
        for name, (sql, params) in shapes.items():
            plan = " | ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))
            assert "TEMP B-TREE" not in plan and "SCAN j " not in plan + " ", (name, plan)
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_relative_timeframe_is_frozen_for_the_whole_investigation(journal_db, monkeypatch):
    """The time window an investigation started with is the window every one
    of its pages uses: wall-clock time passing between the first page and a
    Last jump changes neither the final page nor its neighbours. A new
    investigation takes a new window."""
    import time as real_time
    now = [real_time.time()]
    monkeypatch.setattr(activity_routes.time, "time", lambda: now[0])
    await _record(_event(index) for index in range(1, 1001))
    async with database.get_db() as db:
        # One event every two minutes, none on a window edge: 720 fall in the last 24 hours.
        await db.execute("UPDATE event_journal SET occurred_at = ? - (1000 - id) * 120 - 60", (now[0],))
        await db.commit()
    first = await _page(timeframe="24h", limit=100)
    window = first["window_start"]
    assert window == pytest.approx(now[0] - 86400)
    frozen = {"timeframe": "24h", "limit": 100, "snapshot": first["snapshot"], "window_start": window}
    pages, page = [[item["id"] for item in first["items"]]], first
    while page["has_more"]:
        page = await _page(**frozen, before=page["next_before"])
        pages.append([item["id"] for item in page["items"]])
    assert sum(map(len, pages)) == 720 and len(pages[-1]) == 20

    now[0] += 2 * 3600                                                    # two hours pass
    last = await _page(**frozen, last=True)
    assert last["window_start"] == window and last["page"] == len(pages)
    assert [item["id"] for item in last["items"]] == pages[-1]
    walked, page = [pages[-1]], last
    while page["has_newer"]:
        page = await _page(**frozen, after=page["items"][0]["id"])
        walked.insert(0, [item["id"] for item in page["items"]])
    assert walked == pages
    following = await _page(**frozen, before=pages[-2][-1])                   # Next from the page before Last
    assert [item["id"] for item in following["items"]] == pages[-1]

    # A new investigation measures its own window from now.
    fresh = await _page(timeframe="24h", limit=100, snapshot=first["snapshot"], last=True)
    assert fresh["window_start"] == pytest.approx(now[0] - 86400)
    assert [item["id"] for item in fresh["items"]] != pages[-1]
    # Without a relative window there is nothing to freeze.
    assert (await _page(limit=100))["window_start"] is None
    with pytest.raises(HTTPException) as invalid:
        await _page(limit=100, window_start=window)
    assert invalid.value.status_code == 400


# ── The By-item view (ENH-03): view=grouped and transfer=<id> ────────────────

def _entries(page):
    """A grouped page as ("T", transfer id) / ("E", event id) entries."""
    return [("T", item["transfer_id"]) if item["kind"] == "transfer" else ("E", item["event"]["id"])
            for item in page["items"]]


async def _grouped_pages(**query):
    page = await _page(view="grouped", **query)
    pages = [_entries(page)]
    while page["has_more"]:
        assert page["next_before"] == (page["items"][-1].get("newest_id") or page["items"][-1]["event"]["id"])
        page = await _page(view="grouped", before=page["next_before"], snapshot=page["snapshot"], **query)
        pages.append(_entries(page))
    return pages, page


@pytest.mark.asyncio
async def test_grouped_pages_order_each_item_by_its_newest_match_and_walk_every_group_once(journal_db):
    # id: 1 T1, 2 -, 3 T2, 4 T1, 5 T3 related T1, 6 -, 7 T2, 8 T4, 9 T1
    await _record([_event(1, transfer_id=1, name="one"), _event(2), _event(3, transfer_id=2, name="two"),
                   _event(4, transfer_id=1, name="one"), _event(5, transfer_id=3, related=1, name="three"),
                   _event(6), _event(7, transfer_id=2, name="two"), _event(8, transfer_id=4, name="four"),
                   _event(9, transfer_id=1, name="one")])
    # Hand-derived: T1@9, T4@8, T2@7, event 6, T3@5 (its event 5 also T1's, already placed), event 2.
    pages, final = await _grouped_pages(limit=2)
    assert pages == [[("T", 1), ("T", 4)], [("T", 2), ("E", 6)], [("T", 3), ("E", 2)]]
    assert final["has_more"] is False and final["next_before"] is None and final["view"] == "grouped"
    first = await _page(view="grouped", limit=10)
    heads = {item["transfer_id"]: item for item in first["items"] if item["kind"] == "transfer"}
    assert {ref: (head["newest_id"], head["events"], head["events_more"]) for ref, head in heads.items()} == {
        1: (9, 4, False), 4: (8, 1, False), 2: (7, 2, False), 3: (5, 1, False)}
    # A standalone event is exactly its Everything row; nothing is hidden.
    everything = {item["id"]: item for item in (await _page(limit=10))["items"]}
    assert [item["event"] for item in first["items"] if item["kind"] == "event"] == [everything[6], everything[2]]
    # Without a transfer row the header keeps the name its newest event recorded, and is unavailable.
    assert heads[1]["name"] == "one" and heads[1]["available"] is False and heads[1]["consolidated_into"] is None

    # An event naming two NEW transfers places both together, never split
    # across pages (a page may then hold limit + 1); events recorded during
    # the investigation never shift it.
    await _record([_event(10, transfer_id=5), _event(11, transfer_id=6, related=7), _event(12, transfer_id=8)])
    pages, final = await _grouped_pages(limit=2)
    assert pages[0] == [("T", 8), ("T", 6), ("T", 7)]
    snapshot = final["snapshot"]
    await _record([_event(13, transfer_id=4), _event(14)])
    walked, page = [], await _page(view="grouped", limit=2, snapshot=snapshot)
    walked.extend(_entries(page))
    while page["has_more"]:
        page = await _page(view="grouped", limit=2, snapshot=snapshot, before=page["next_before"])
        assert page["newer_available"] is True
        walked.extend(_entries(page))
    assert walked == [entry for each in pages for entry in each]
    assert walked == [("T", 8), ("T", 6), ("T", 7), ("T", 5), ("T", 1), ("T", 4), ("T", 2), ("E", 6), ("T", 3),
                      ("E", 2)]


@pytest.mark.asyncio
async def test_grouped_paging_matches_a_reference_grouping_over_a_larger_interleaved_history(journal_db):
    import random
    rng = random.Random(7)
    events = []
    for index in range(1, 1601):
        roll = rng.random()
        transfer = None if roll < .15 else rng.randint(1, 120)
        related = rng.randint(1, 120) if transfer and roll > .93 else None
        category = "routing" if index % 4 == 0 else "transfer"
        events.append(_event(index, transfer_id=transfer, related=related, category=category))
    await _record(events)
    for query in ({}, {"category": "routing"}):
        # The reference: every entry with its newest matching id, newest first;
        # a dual event's two transfers in subject-then-related order.
        newest, order = {}, []
        for index in range(1600, 0, -1):
            event = events[index - 1]
            if query and event.category != "routing":
                continue
            refs = [ref for ref in (event.transfer_id, event.related_transfer_id) if ref is not None] or [None]
            for ref in dict.fromkeys(refs):
                key = ("E", index) if ref is None else ("T", int(ref))
                if key not in newest:
                    newest[key] = index
                    order.append(key)
        pages, _final = await _grouped_pages(limit=25, **query)
        walked = [entry for each in pages for entry in each]
        assert walked == order and len(walked) == len(set(walked))
        assert all(len(each) <= 26 for each in pages)


@pytest.mark.asyncio
async def test_an_event_naming_two_transfers_is_in_both_histories_and_transfer_ands_every_filter(journal_db):
    await _record([
        _event(1, transfer_id=1, message="alpha one"), _event(2, transfer_id=2, message="alpha two"),
        _event(3, transfer_id=2, related=1, message="ownership converged", category="consolidation"),
        _event(4, transfer_id=1, message="beta one", severity="error"), _event(5, message="alpha standalone"),
    ])
    await _index_all()
    ids = lambda page: [item["id"] for item in page["items"]]
    assert ids(await _page(transfer=1)) == [4, 3, 1] and ids(await _page(transfer=2)) == [3, 2]
    # transfer is AND: text, severity and category narrow ONE transfer's history...
    assert ids(await _page(transfer=1, search="alpha")) == [1]
    assert ids(await _page(search="alpha")) == [5, 2, 1]
    assert ids(await _page(transfer=1, level="error")) == [4]
    assert ids(await _page(transfer=2, category="consolidation")) == [3]
    # ... where #id search is an alternative: #2 within transfer 1 is their shared event only.
    assert ids(await _page(transfer=1, search="#2")) == [3]
    assert ids(await _page(transfer=3)) == [] and (await _page(transfer=3))["has_more"] is False
    # A filtered By-item view shows a group when ANY of its events matches,
    # counts only its matches, and its expansion is the transfer's full history.
    grouped = await _page(view="grouped", category="consolidation")
    assert [(item["transfer_id"], item["events"]) for item in grouped["items"]] == [(2, 1), (1, 1)]
    errors = await _page(view="grouped", level="error")
    assert _entries(errors) == [("T", 1)] and errors["items"][0]["newest_id"] == 4
    searched = await _page(view="grouped", search="alpha")
    assert _entries(searched) == [("E", 5), ("T", 2), ("T", 1)]
    assert [item.get("events") for item in searched["items"]] == [None, 1, 1]
    # One transfer's pages walk its history in the shared pager, Next by Next.
    await _record(_event(index, transfer_id=1) for index in range(6, 131))
    first = await _page(transfer=1, limit=50, snapshot=None)
    assert first["has_more"] and len(first["items"]) == 50
    rest = await _page(transfer=1, limit=100, before=first["next_before"], snapshot=first["snapshot"])
    assert not rest["has_more"] and ids(first) + ids(rest) == [*range(130, 5, -1), 4, 3, 1]


@pytest.mark.asyncio
async def test_grouped_view_refuses_last_and_the_newer_neighbour(journal_db):
    await _record(_event(index, transfer_id=index % 7 or None) for index in range(1, 60))
    first = await _page(view="grouped", limit=3)
    for anchor in ({"last": True}, {"after": first["items"][0]["newest_id"]}):
        with pytest.raises(HTTPException) as refused:
            await _page(view="grouped", limit=3, snapshot=first["snapshot"], **anchor)
        assert refused.value.status_code == 400 and refused.value.code == "activity.grouped_newest_only"
    # Never a page count: the pager offers no Last.
    assert first["has_more"] and first["more_after_next"] is None and "page" not in first


def _explained(conn, sql, params):
    return " | ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))


@pytest.mark.asyncio
async def test_grouped_and_transfer_query_plans_are_driven_by_the_transfer_indexes(journal_db, monkeypatch):
    """The plans of the SQL these views actually run, captured as executed:
    a transfer's history, its group's earlier-page check and its bounded count
    are driven by the two transfer indexes WHATEVER else is filtered -- a
    category that holds most of the journal never drives them -- text is read
    from the index once per statement (never one lookup per event), the
    checks and counts of a page are one statement each, and the grouped walk
    is the Everything page's own index walk."""
    await _record(_event(index, category="routing" if index % 2 else "execution", transfer_id=index % 9 or None,
                         message=f"needle {index}") for index in range(1, 401))
    await _index_all()
    seen = []
    for name in ("fetchall", "fetchone"):
        original = getattr(database._DbConnection, name)

        async def capture(self, sql, params=(), _original=original):
            if "event_journal j" in sql:
                seen.append((sql, list(params)))
            return await _original(self, sql, params)
        monkeypatch.setattr(database._DbConnection, name, capture)

    shapes = {
        "transfer": {"transfer": 3},
        "transfer+category": {"transfer": 3, "category": "routing"},
        "transfer+category+severity+search": {"transfer": 3, "category": "routing", "level": "info",
                                              "search": "needle"},
        "transfer+window": {"transfer": 3, "timeframe": "24h"},
        "grouped+category": {"view": "grouped", "category": "routing", "limit": 3},
        "grouped+search": {"view": "grouped", "search": "needle", "limit": 3},
    }
    conn = sqlite3.connect(database.DB_PATH)
    plans = {}
    try:
        for name, query in shapes.items():
            seen.clear()
            first = await _page(**query)
            if query.get("view") == "grouped":
                # The next page runs the earlier-page check as well.
                await _page(**query, before=first["next_before"], snapshot=first["snapshot"])
            for sql, params in seen:
                kind = ("walk" if "ORDER BY" in sql and re.search(r"j\.transfer_id, j\.related_transfer_id\s+FROM", sql)
                        else "member" if ("(j.transfer_id = ? OR j.related_transfer_id = ?)" in sql
                                          or "(j.transfer_id = g.ref OR j.related_transfer_id = g.ref)" in sql)
                        else "other")
                plan = _explained(conn, sql, params)
                plans.setdefault(name, []).append((kind, plan))
                assert "SCAN j " not in plan + " " and "SCAN event_journal " not in plan + " ", (name, sql, plan)
                if kind == "member":
                    # Both transfer indexes, no filter index; text read from the index once, in an id range.
                    assert "idx_event_journal_transfer" in plan and "idx_event_journal_related" in plan, (name, plan)
                    assert "idx_event_journal_category" not in plan and "idx_event_journal_severity" not in plan
                    assert "SEARCH j USING INDEX idx_event_journal_occurred" not in plan, (name, plan)
                    assert "EXISTS VIRTUAL TABLE" not in plan, (name, plan)
                    if "search" in query:
                        assert "LIST SUBQUERY" in plan and "SCAN event_journal_fts VIRTUAL TABLE INDEX 0:M3>" in plan, plan
            kinds = [kind for kind, _ in plans[name]]
            assert "member" in kinds, name
            if query.get("view") == "grouped":
                # Two pages: one count statement each, plus one earlier-page check on the second.
                assert kinds.count("member") == 3, (name, kinds)
            if query.get("view") == "grouped":
                walks = [plan for kind, plan in plans[name] if kind == "walk"]
                assert walks and all("TEMP B-TREE" not in plan for plan in walks), (name, walks)
                if "search" in query:
                    assert all(plan.startswith("SCAN f VIRTUAL TABLE") for plan in walks), walks
                else:
                    assert all("idx_event_journal_category" in plan for plan in walks), walks
    finally:
        conn.close()
    print("\n".join(f"{name}: [{kind}] {plan}" for name, entries in plans.items() for kind, plan in entries))


@pytest.mark.asyncio
async def test_groups_outlive_deletion_consolidation_and_renaming_under_their_transfer_id(p2):
    """Real transfers through the real engine: a group is its transfer id,
    headed by the transfer's CURRENT title, never by a name an event stored."""
    from test_candidate_provenance_consolidation import admit

    canonical = await admit(p2, p2.a, "submission-a")
    await p2.engine.resolve_pending()
    merged = await admit(p2, p2.b, "submission-b")
    await p2.engine.resolve_pending()
    # A third, different object (its own content): independent, not merged.
    distinct_content(p2.a, p2.executor, "before.bin", b"befo")
    gone = await admit(p2, p2.a, "submission-c", name="before.bin")
    await p2.engine.resolve_pending()
    relation = await p2.engine.canonical.consolidation(merged.id)
    assert relation["consolidated_into"] == canonical.id
    await p2.repository.delete(gone.id, remote=False)
    # A rename after its events: the title now comes from a file the events never named.
    async with database.get_db() as db:
        await db.execute("UPDATE download_files SET filename='after.bin' WHERE torrent_id=?", (gone.id,))
        await db.commit()
    await _index_all()

    heads = {item["transfer_id"]: item for item in (await _page(view="grouped"))["items"]
             if item["kind"] == "transfer"}
    assert set(heads) == {canonical.id, merged.id, gone.id}
    # Deleted: still its own group, unavailable, under its current title.
    assert heads[gone.id]["available"] is False and heads[gone.id]["name"] == "after.bin"
    # Consolidated: its own group, naming the transfer it was merged into -- the transfer projection's own answer.
    assert heads[merged.id]["available"] is True
    assert heads[merged.id]["consolidated_into"] == relation["consolidated_into"] == canonical.id
    assert heads[canonical.id]["consolidated_into"] is None and heads[canonical.id]["available"] is True
    # Every group's count is its whole history in the snapshot, which its expansion pages.
    for transfer_id, head in heads.items():
        history = await _page(transfer=transfer_id, limit=250)
        assert head["events"] == len(history["items"]) > 0 and head["newest_id"] == history["items"][0]["id"]
    # Name search reads the name each event recorded (the disclosed rename gap):
    # the old name still finds the group, the new one finds nothing yet.
    assert [item["transfer_id"] for item in (await _page(view="grouped", search="before.bin"))["items"]] == [gone.id]
    assert (await _page(view="grouped", search="after.bin"))["items"] == []
