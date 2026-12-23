"""``GET /api/torrents/{id}/files``: a transfer's actual files, a bounded page at
a time, each with its own facts alone, to whoever may read transfers and
nobody else; and the count the lists offer it by."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import pytest_asyncio

import api.operational_downloads as edge
import db.database as database
from core.display_errors import DisplayError
from auth.accounts import Role
from test_access_control import served  # noqa: F401  (the real application and its authorization boundary)
from transfers.models import ContinuationStrategy
from transfers.recovery_repository import TransferRepository

pytestmark = pytest.mark.asyncio

SHOWN = {"id", "filename", "status", "presentation_status", "presentation_label", "presentation_badge_status",
         "presentation_error_category", "presentation_retry_at",
         "quiescence_reason", "progress", "active_execution_progress", "active_execution_basis"}
SECRET = "https://user:pw@host.example/private/token?sig=abc"
REFUSED = json.dumps({"category": "rate_limited", "diagnostic": f"refused at {SECRET}"})


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "files.db")
    await database.init_db()
    return SimpleNamespace(repository=TransferRepository(), engine=None, definitions={})


async def seed(transfer_id, rows, *, total_status="downloading"):
    """``rows``: dicts over a queued 1000-byte file ``f<n>``."""
    async with database.get_db() as db:
        await db.execute("INSERT INTO torrents(id,hash,name,status) VALUES(?,?,?,?)",
                         (transfer_id, f"h{transfer_id}", f"t{transfer_id}", total_status))
        for index, given in enumerate(rows):
            row = {"id": transfer_id * 10_000 + index, "filename": f"f{index:04}.bin", "status": "queued",
                   "size_bytes": 1000, "request_id": f"r{transfer_id}-{index}", "blocked": 0, "mirror_state": None, **given}
            valid, writer = row.pop("valid", 0), row.pop("writer", None)
            waiting, wake = row.pop("waiting", None), row.pop("wake", None)
            if row["request_id"]:
                await db.execute("INSERT INTO transfer_requests(id,transfer_id,ordinal,payload,state) "
                                 "VALUES(?,?,?,?,'resolved')", (row["request_id"], transfer_id, index,
                                                                json.dumps({"kind": "parcel", "payload": SECRET})))
            row.update(torrent_id=transfer_id, local_path=f"/private/{row['filename']}", download_url=SECRET,
                       candidates=json.dumps([{"id": "c", "endpoints": [{"address": SECRET}]}]))
            await db.execute(f"INSERT INTO download_files({','.join(row)}) VALUES({','.join('?' * len(row))})",
                             tuple(row.values()))
            if writer:
                attempt = f"e{row['id']}"
                await db.execute("""INSERT INTO execution_attempts(id,transfer_id,artifact_id,executor_id,handle,state,
                                    authorized,progress,continuation) VALUES(?,?,?,'x','{}','running',1,?,?)""",
                                 (attempt, transfer_id, row["id"], json.dumps(writer),
                                  json.dumps({"strategy": ContinuationStrategy.DESTINATION_AWARE.value, "capabilities": []})))
                await db.execute("UPDATE download_files SET execution_attempt_id=? WHERE id=?", (attempt, row["id"]))
            if valid:
                await db.execute("INSERT INTO artifact_material_state(artifact_id,destination,valid_ranges) VALUES(?,'x',?)",
                                 (row["id"], json.dumps([[0, valid]])))
            if waiting:
                await db.execute("INSERT INTO artifact_recovery_state(artifact_id,transfer_id,quiescence_reason,"
                                 "wake_condition) VALUES(?,?,?,?)", (row["id"], transfer_id, waiting, wake))
        await db.commit()


async def switch_sources(transfer_id):
    """Every file's source was switched since: each waits for its new provider."""
    files = f"FROM download_files f WHERE f.torrent_id={transfer_id}"
    async with database.get_db() as db:
        for attempt, ordinal, operation in (("old", 0, "resolve"), ("new", 1, "operator_switch")):
            await db.execute("INSERT INTO resolution_attempts(id,request_id,provider_id,state) "
                             f"SELECT '{attempt}-'||f.id,f.request_id,'{attempt}','succeeded' {files}")
            await db.execute("INSERT INTO route_attempt_provenance(resolution_attempt_id,transfer_id,request_id,ordinal,"
                             f"operation) SELECT '{attempt}-'||f.id,f.torrent_id,f.request_id,2*f.id+{ordinal},"
                             f"'{operation}' {files}")
        await db.execute("INSERT INTO canonical_candidate_bindings(id,canonical_artifact_id,candidate_id,provider_id,role,"
                         f"candidate_order) SELECT f.id,f.id,'c','old','canonical',1 {files}")
        await db.execute("INSERT INTO canonical_candidate_origins(binding_id,contributing_artifact_id,"
                         "contributing_transfer_id,request_id,resolution_attempt_id,discovered_candidate_id) "
                         f"SELECT f.id,f.id,f.torrent_id,f.request_id,'old-'||f.id,'c' {files}")
        await db.commit()


async def read(store, transfer_id, offset=0, limit=100):
    return await edge.list_transfer_files(transfer_id, offset=offset, limit=limit, application=store)


async def test_each_file_shows_its_own_facts_and_only_actual_files_are_listed(store):
    await seed(1, [
        {"status": "completed", "normalized_error": REFUSED},
        {"status": "downloading", "valid": 250},
        {"status": "downloading", "writer": {"completed_bytes": 600, "total_bytes": 800}},
        {"status": "recovery_wait", "waiting": "retry_backoff", "wake": "retry_at:1900000000.5", "normalized_error": REFUSED},
        {"size_bytes": 0, "size_knowledge": "unknown"},
        {"mirror_state": "standby"}, {"blocked": 1}, {"request_id": None},
    ])
    page = await read(store, 1)
    assert (page["total"], page["offset"], len(page["files"])) == (5, 0, 5)
    assert [(item["presentation_status"], item["progress"], item["active_execution_progress"])
            for item in page["files"]] == [
        ("completed", 100.0, None), ("downloading", 25.0, None), ("downloading", 0.0, 75.0),
        ("waiting_for_retry", 0.0, None), ("queued", None, None)]
    # The failure a waiting file's status names, with its real schedule: that file's alone, and none once it is done.
    assert [(item["presentation_error_category"], item["presentation_retry_at"]) for item in page["files"]] == [
        (None, None), (None, None), (None, None), ("rate_limited", 1900000000.5), (None, None)]
    async with database.get_db() as db:                   # paused, the wait names no next attempt
        await db.execute("INSERT INTO transfer_pause_intents(torrent_id,paused) VALUES(1,1)")
        await db.commit()
    paused = (await store.repository.transfer_files(1, offset=3, limit=1))["files"][0]
    assert (paused["presentation_status"], paused["presentation_error_category"], paused["presentation_retry_at"]) == (
        "paused", "rate_limited", None)
    # Least privilege: these fields, and nothing of where a file is or comes from.
    assert all(set(item) == SHOWN for item in page["files"])
    assert not any(secret in json.dumps(page) for secret in ("host.example", "/private", "token", "endpoints", "refused at"))


async def test_a_large_transfer_is_read_a_page_at_a_time_to_its_last_file(store, monkeypatch):
    await seed(2, [{} for _ in range(2000)])
    await switch_sources(2)
    async with database.get_db() as db:                   # every file is held, asked about as a whole or as a page
        whole = await store.repository._replacement_held_artifacts(db, (2,))
        some = await store.repository._replacement_held_artifacts(db, (2,), [20_005, 20_001, 99])
    assert len(whole) == 2000 and some == {20_001, 20_005}
    reads = []
    real = database._DbConnection.fetchall

    async def counted(self, sql, params=()):
        rows = await real(self, sql, params)
        reads.append(len(rows))
        return rows

    monkeypatch.setattr(database._DbConnection, "fetchall", counted)
    seen, costs = [], []
    for offset in range(0, 2000, 100):
        reads.clear()
        page = await read(store, 2, offset)
        assert page["total"] == 2000 and len(page["files"]) == 100
        assert {item["presentation_status"] for item in page["files"]} == {"waiting_for_provider"}
        costs.append(len(reads))
        assert max(reads) <= 100                      # nothing reads the whole transfer into memory
        seen += [item["filename"] for item in page["files"]]
    assert seen == [f"f{index:04}.bin" for index in range(2000)]
    assert len(set(costs)) == 1 and costs[0] <= 5     # the same few reads for any page: no read per file
    assert (await read(store, 2, 5000))["files"] == []


async def test_the_lists_count_is_the_files_reads_total(store):
    await seed(3, [{}, {}, {"mirror_state": "standby"}])
    await seed(4, [{}, {"mirror_state": "standby"}, {"blocked": 1}])       # one file and its mirror
    listed = await edge.list_operational_torrents(status=None, search=None, limit=0, offset=0, order=None,
                                                  application=store, request=None)
    counts = {item["id"]: item["actual_file_count"] for item in listed["items"]}
    assert counts == {3: 2, 4: 1}
    assert {key: (await read(store, key))["total"] for key in counts} == counts
    assert (await store.repository.presentation(3))["actual_file_count"] == 2


async def test_an_unknown_transfer_is_not_found(store):
    with pytest.raises(DisplayError) as refused:
        await read(store, 99)
    assert refused.value.status_code == 404


async def test_the_authorization_boundary_answers_readers_and_refuses_everyone_else(served, monkeypatch):  # noqa: F811
    import main

    client, as_ = served
    monkeypatch.setattr(main.app.state.application, "repository", TransferRepository(), raising=False)
    await seed(5, [{}, {"status": "completed"}])
    path = "/api/torrents/5/files?offset=1&limit=1"
    for role in (Role.USER, Role.READONLY, Role.ADMIN):
        answer = await client.get(path, headers=as_(role))
        assert answer.status_code == 200, (role, answer.text)
        page = answer.json()
        assert (page["total"], [item["filename"] for item in page["files"]]) == (2, ["f0001.bin"])
        assert set(page["files"][0]) == SHOWN
    # An integration's token, which holds no transfers.read, and nobody at all: refused
    # before the transfer is looked at, so existing or not reads the same.
    for headers, status in ((as_(Role.INTEGRATION), 403), ({}, 401)):
        refused, absent = [await client.get(f"/api/torrents/{number}/files", headers=headers) for number in (5, 99)]
        assert (refused.status_code, absent.status_code) == (status, status)
        assert "f0001" not in refused.text and "files" not in refused.json()
    assert (await client.get("/api/torrents/99/files", headers=as_(Role.USER))).status_code == 404
    assert (await client.get("/api/torrents/5/files?limit=101", headers=as_(Role.USER))).status_code == 422
