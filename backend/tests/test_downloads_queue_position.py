"""Downloads ``queue_position``: each queue member's place in the whole operator queue.

A read-only projection of the canonical queue order (``TransferRepository.queue``:
``torrents.priority`` descending, then the older transfer), computed inside the one
Downloads page statement. It is the real rank -- not the row's index in a filtered,
searched, reordered or paginated list -- and ``None`` for a row with no place in the
queue (settled history). Every caller the list admits sees every transfer, so each one
reads the same rank; a caller the list refuses (an Integration) reads none.
"""
from __future__ import annotations

import pytest

import db.database as database
from auth.accounts import Role
from test_access_control import served  # noqa: F401 -- the real application, its roles and sessions
from test_v113_downloads_queue_priority import _page, _seed, move, queue_lab, submit
from transfers.models import SubmissionDemand, TransferRequest
from transfers.recovery_repository import TransferRepository

pytestmark = pytest.mark.asyncio

# Unfinished work in every status, settled history in every settled status.
ROWS = [
    (1, "downloading", 0, "2026-05-01 10:00:00", None),
    (2, "queued", 5, "2026-05-02 10:00:00", None),
    (3, "paused", 0, "2026-05-03 10:00:00", None),
    (4, "completed", 9, "2026-05-04 10:00:00", "2026-06-01 10:00:00"),
    (5, "pending", 2, "2026-05-05 10:00:00", None),
    (6, "completed", 0, "2026-05-06 10:00:00", "2026-06-03 10:00:00"),
    (7, "cancelled", 0, "2026-04-01 10:00:00", None),
    (8, "error", 0, "2026-05-08 10:00:00", None),
    (9, "deleted", 0, "2026-05-09 10:00:00", None),
    (10, "consolidated", 0, "2026-05-10 10:00:00", None),
]
# The canonical queue for ROWS: 2 (priority 5), 5 (2), then 1, 3, 8 by age.
CANONICAL = {2: 1, 5: 2, 1: 3, 3: 4, 8: 5}


def positions(items):
    return {item["id"]: item["queue_position"] for item in items}


async def test_the_rank_is_the_canonical_queue_place_in_every_view_and_none_for_history(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    await database.init_db()
    _seed(db_path, ROWS)
    # The canonical owner's own order, independently: the rank is its index + 1.
    assert {tid: index + 1 for index, tid in enumerate(await TransferRepository().queue())} == CANONICAL

    # Paged in queue order: page 2 starts at the 4th place, not at 1.
    pages = [await _page(order="queue", limit=3, offset=offset) for offset in (0, 3, 6)]
    assert [positions(items) for _ids, _total, items in pages] == [
        {2: 1, 5: 2, 1: 3}, {3: 4, 8: 5, 6: None}, {4: None, 7: None}]
    # Newest first: the same ranks, though the list index differs.
    ids, _total, items = await _page(limit=0)
    assert ids == [8, 6, 5, 4, 3, 2, 1, 7]
    assert positions(items) == {**CANONICAL, 6: None, 4: None, 7: None}
    # A status filter or a search shows the transfer's place in the whole queue.
    assert positions((await _page(order="queue", status="paused"))[2]) == {3: 4}
    assert positions((await _page(order="queue", status="error"))[2]) == {8: 5}
    assert positions((await _page(order="queue", search="transfer 1"))[2]) == {1: 3}
    assert positions((await _page(status="completed"))[2]) == {6: None, 4: None}
    # Every row carries the field, a queue member always an integer.
    for _ids, _total, items in pages:
        for item in items:
            assert item["queue_position"] is None or (item["queue_member"] and type(item["queue_position"]) is int)


async def test_the_rank_follows_a_reorder_and_a_settled_transfer_leaves_the_queue(tmp_path, monkeypatch):
    core = await queue_lab(tmp_path, monkeypatch)
    first, second, third = [await submit(core, name) for name in ("first", "second", "third")]

    async def ranks():
        return positions((await _page_for(core))["items"])

    assert await ranks() == {first: 1, second: 2, third: 3}
    # The one priority endpoint moves ``third`` to the front; the list reads the new places.
    assert (await move(core, third, before_id=first))["ok"] is True
    assert await ranks() == {third: 1, first: 2, second: 3}
    # A transfer that leaves the queue has no place, and the rest close up.
    async with database.get_db() as db:
        await db.execute("UPDATE torrents SET status='completed' WHERE id=?", (third,))
        await db.commit()
    assert await ranks() == {third: None, first: 1, second: 2}


async def _page_for(core):
    import api.operational_downloads as downloads

    return await downloads.list_operational_torrents(status=None, search=None, limit=0, offset=0, order="queue",
                                                     application=core.application)


async def test_every_admitted_caller_reads_the_same_rank_across_accounts_and_integration_reads_none(
        served, monkeypatch):  # noqa: F811
    """Transfers demanded by different accounts: Admin, User and ReadOnly -- each
    permitted the whole list -- read one and the same canonical rank on each row, so
    the rank reveals no transfer and no count the caller's own list does not already
    show. The Integration role cannot list transfers, and so reads no rank at all."""
    import main

    client, as_ = served
    repository = TransferRepository()
    monkeypatch.setattr(main.app.state.application, "repository", repository, raising=False)
    monkeypatch.setattr(main.app.state.application, "definitions", [], raising=False)
    admitted = []
    for owner, letter in (("alice", "a"), ("bob", "b"), (f"{Role.USER.value}-id", "c")):
        transfer, _created = await repository.admit(
            (TransferRequest("magnet", "magnet:?xt=urn:btih:" + letter * 40, name=owner, fingerprint=letter * 40),),
            name=owner, demand=SubmissionDemand(owner))
        admitted.append(transfer.id)
    async with database.get_db() as db:      # bob's transfer first, then by age
        await db.execute("UPDATE torrents SET priority=3 WHERE id=?", (admitted[1],))
        await db.commit()
    expected = {admitted[1]: 1, admitted[0]: 2, admitted[2]: 3}

    for role in (Role.ADMIN, Role.USER, Role.READONLY):
        response = await client.get("/api/torrents?order=queue&limit=25&offset=0", headers=as_(role))
        assert response.status_code == 200, (role, response.text)
        assert positions(response.json()["items"]) == expected, role
        # A filtered view of the same caller: the same place, not the list index.
        searched = await client.get("/api/torrents?order=queue&search=alice", headers=as_(role))
        assert positions(searched.json()["items"]) == {admitted[0]: 2}, role
    refused = await client.get("/api/torrents?order=queue", headers=as_(Role.INTEGRATION))
    assert refused.status_code == 403 and "queue_position" not in refused.text
