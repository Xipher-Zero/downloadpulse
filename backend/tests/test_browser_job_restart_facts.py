"""1.0.12: a browser job's ``pause_discards_progress`` (the extension's Stop)
and ``resume_restarts`` (its Restart) are the engine owners' facts
(``TransferEngine.pause_restart_ids`` / ``resume_restart_ids``) for the job's
transfer, derived into the browser projection by ``_plan`` like ``name``, so a
change of either alone is a change the browser's cursor sees."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

import db.database as database
from external.service import BROWSER, ExternalClients
from test_canonical_same_source_and_late_completed_equivalence import world  # noqa: F401 -- fixture
from test_v102_browser_person_controls import clients  # noqa: F401 -- fixture
from test_v102_same_object_claims import _send

pytestmark = pytest.mark.asyncio


class _Engine:
    def __init__(self, stop=(), restart=()):
        self.stop, self.restart, self.asked = set(stop), set(restart), []

    async def pause_restart_ids(self):
        return frozenset(self.stop)

    async def resume_restart_ids(self, transfer_ids):
        self.asked.append(list(transfer_ids))
        return frozenset(int(item) for item in transfer_ids) & frozenset(self.restart)


async def test_the_facts_are_the_engine_owners_for_the_transfer_and_false_without_them():
    engine = _Engine(stop={7}, restart={7})
    assert await ExternalClients(SimpleNamespace(engine=engine))._restart_facts(7) == (True, True)
    assert engine.asked == [[7]]
    assert await ExternalClients(SimpleNamespace(engine=_Engine(stop={8}, restart={9})))._restart_facts(7) == (False, False)
    assert await ExternalClients(SimpleNamespace(engine=None))._restart_facts(7) == (False, False)
    # An engine without the owners claims nothing.
    assert await ExternalClients(SimpleNamespace(engine=SimpleNamespace()))._restart_facts(7) == (False, False)


async def _browser_job(transfer, kind=BROWSER) -> str:
    async with database.get_db() as db:
        demand = await db.fetchone("SELECT id FROM transfer_demands WHERE transfer_id=?", (int(transfer.id),))
        job_id = "job-" + uuid.uuid4().hex
        await db.execute(
            """INSERT INTO external_jobs(id,client_id,account_id,credential_id,idempotency_key,intent_digest,
                   source_kind,source_summary,category,profile_id,profile_snapshot,display_name,reserved_demand_id,
                   demand_id,delivery_id,created_at,accepted_at,updated_at,kind)
               VALUES(?,?,?,?,?,?,'links','{}','','','{}','',?,?,?,1,1,1,?)""",
            (job_id, "c-una", "una", "t-una", job_id, "d", str(uuid.uuid4()), demand["id"], "dlv_" + job_id, kind))
        await db.commit()
    return job_id


async def test_a_flag_change_alone_moves_the_cursor_and_the_revision(world, clients, monkeypatch):  # noqa: F811
    _repository, engine, _executor, _now = world
    transfer = await _send(engine, account="una")
    job_id = await _browser_job(transfer)
    stop, restart = set(), set()

    async def pause_restart_ids():
        return frozenset(stop)

    async def resume_restart_ids(transfer_ids):
        return frozenset(int(item) for item in transfer_ids) & frozenset(restart)

    monkeypatch.setattr(engine, "pause_restart_ids", pause_restart_ids)
    monkeypatch.setattr(engine, "resume_restart_ids", resume_restart_ids)

    first = await clients._refresh(job_id)
    assert (await clients._view(first))["pause_discards_progress"] is False
    # Nothing changed: no new revision.
    assert (await clients._refresh(job_id))["revision"] == first["revision"]

    stop.add(int(transfer.id))
    moved = await clients._refresh(job_id)
    assert (moved["revision"], moved["change_seq"] > first["change_seq"]) == (first["revision"] + 1, True)
    view = await clients._view(moved)
    assert (view["pause_discards_progress"], view["resume_restarts"]) == (True, False)
    assert view["cursor"] == moved["change_seq"]

    stop.clear()
    restart.add(int(transfer.id))
    again = await clients._refresh(job_id)
    assert again["revision"] == moved["revision"] + 1 and again["change_seq"] > moved["change_seq"]
    assert json.loads(again["projection"])["resume_restarts"] is True


async def test_a_projection_from_before_1_0_12_reads_false(world, clients):  # noqa: F811
    _repository, engine, _executor, _now = world
    transfer = await _send(engine, account="una")
    job = await clients._refresh(await _browser_job(transfer))
    stale = dict(job, projection=json.dumps({k: v for k, v in json.loads(job["projection"]).items()
                                             if k not in {"pause_discards_progress", "resume_restarts"}}))
    view = await clients._view(stale)
    assert (view["pause_discards_progress"], view["resume_restarts"]) == (False, False)
