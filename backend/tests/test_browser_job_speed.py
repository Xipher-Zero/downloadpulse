"""1.0.13: a browser job's ``bytes_per_second`` (the extension popup's speed)
is the Downloads row's own per-download speed, read at view time with the
estimate from their one owner (``TransferEngine.acquisition_progress``) for
the transfer the job follows now (its own, or the one it was consolidated
onto). The figure is never in the projection: a figure changing while it
moves writes nothing. Only its class (``rate_state``: moving, a measured 0,
no figure) is, so a stall, its end or a lapse moves the cursor once.
``None`` unless downloading, without an engine, or while the owner has no
figure."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import db.database as database
from external.service import ExternalClients
from test_browser_job_restart_facts import _browser_job
from test_canonical_same_source_and_late_completed_equivalence import world  # noqa: F401 -- fixture
from test_v102_browser_person_controls import clients  # noqa: F401 -- fixture
from test_v102_same_object_claims import _send

pytestmark = pytest.mark.asyncio

ETA = (90, False, False, False)


class _Engine:
    """The owner's answer for transfer 7, and what it was asked."""

    def __init__(self, etas=None, rates=None):
        self.etas, self.rates, self.asked = dict(etas or {}), dict(rates or {}), []

    async def acquisition_progress(self, transfer_ids):
        self.asked.append(list(transfer_ids))
        return self.etas, self.rates


def _service(engine, serving=7):
    async def demand(_demand_id):
        return {"transfer_id": 7}

    async def control_target(transfer_id):
        assert transfer_id == 7
        return serving
    return SimpleNamespace(application=SimpleNamespace(engine=engine), repository=SimpleNamespace(demand=demand),
                           _control_target=control_target)


async def test_the_speed_is_the_owners_figure_read_with_the_estimate_and_none_without_one():
    downloading, job = {"reason": "downloading"}, {"demand_id": "d"}
    engine = _Engine(etas={7: ETA}, rates={7: 12_940_000})
    assert await ExternalClients._acquisition(_service(engine), job, downloading) == (
        {"seconds": 90, "held": False, "estimated": False, "indeterminate": False}, 12_940_000)
    assert engine.asked == [[7]]                                   # one read of the owner for both
    # The owner has no rate yet (just started): no speed, the estimate as it is.
    assert await ExternalClients._acquisition(_service(_Engine(etas={7: ETA})), job, downloading) == (
        {"seconds": 90, "held": False, "estimated": False, "indeterminate": False}, None)
    # A measured 0 is the owner's 0, never dropped.
    assert (await ExternalClients._acquisition(_service(_Engine(rates={7: 0})), job, downloading))[1] == 0
    # Not downloading, or no engine: nothing, and the owner is not asked.
    idle = _Engine(etas={7: ETA}, rates={7: 1})
    assert await ExternalClients._acquisition(_service(idle), job, {"reason": "paused"}) == (None, None)
    assert idle.asked == []
    assert await ExternalClients._acquisition(_service(None), job, downloading) == (None, None)
    # Consolidated onto transfer 9: the speed and estimate are 9's, the one it follows now.
    following = _Engine(etas={9: ETA}, rates={7: 1, 9: 5_000_000})
    assert (await ExternalClients._acquisition(_service(following, serving=9), job, downloading))[1] == 5_000_000
    assert following.asked == [[9]]


async def test_the_rate_state_is_the_owners_figure_classified():
    service = lambda rates: SimpleNamespace(application=SimpleNamespace(engine=_Engine(rates=rates)))  # noqa: E731
    assert await ExternalClients._rate_state(service({7: 12_940_000}), 7) == "moving"
    assert await ExternalClients._rate_state(service({7: 1}), 7) == "moving"
    assert await ExternalClients._rate_state(service({7: 0}), 7) == "zero"
    assert await ExternalClients._rate_state(service({}), 7) is None
    assert await ExternalClients._rate_state(SimpleNamespace(application=SimpleNamespace(engine=None)), 7) is None


async def test_a_downloading_jobs_view_carries_the_speed_and_only_a_stall_or_its_end_moves_the_cursor(
        world, clients, monkeypatch):  # noqa: F811
    _repository, engine, _executor, _now = world
    transfer = await _send(engine, account="una")
    job_id = await _browser_job(transfer)
    async with database.get_db() as db:
        await db.execute("UPDATE torrents SET status='downloading' WHERE id=?", (int(transfer.id),))
        await db.commit()
    rates = {int(transfer.id): 12_940_000}

    async def acquisition_progress(transfer_ids):
        return {}, {item: rates[item] for item in transfer_ids if item in rates}

    monkeypatch.setattr(engine, "acquisition_progress", acquisition_progress)

    async def step(rate):
        """Set the owner's figure, refresh, and say what the browser would list."""
        if rate is None:
            rates.pop(int(transfer.id), None)
        else:
            rates[int(transfer.id)] = rate
        job = await clients._refresh(job_id)
        return job, await clients._view(job)

    first, view = await step(12_940_000)
    assert (view["reason"], view["bytes_per_second"]) == ("downloading", 12_940_000)
    stored = json.loads(first["projection"])
    assert stored["rate_state"] == "moving" and "bytes_per_second" not in stored
    # A figure changing while it moves: shown at once, no new revision, cursor or write.
    again, view = await step(155_000_000)
    assert (again["revision"], again["change_seq"], again["projection"]) == (
        first["revision"], first["change_seq"], first["projection"])
    assert view["bytes_per_second"] == 155_000_000
    # The bytes stop: the owner's measured 0 moves the cursor once, and the listing shows it.
    stalled, view = await step(0)
    assert (stalled["revision"], stalled["change_seq"] > again["change_seq"]) == (again["revision"] + 1, True)
    assert view["bytes_per_second"] == 0
    still, _ = await step(0)
    assert (still["revision"], still["change_seq"]) == (stalled["revision"], stalled["change_seq"])
    # The owner loses its figure: once more, and the listing says null.
    lapsed, view = await step(None)
    assert lapsed["revision"] == stalled["revision"] + 1 and view["bytes_per_second"] is None
    assert (await step(None))[0]["revision"] == lapsed["revision"]
    # Moving again: once.
    moving, view = await step(2_000_000)
    assert moving["revision"] == lapsed["revision"] + 1 and view["bytes_per_second"] == 2_000_000
    assert (await step(3_000_000))[0]["revision"] == moving["revision"]
    # Consolidated onto another transfer: the one it follows now (core's serving_transfer).
    serving = int(transfer.id) + 1000
    rates[serving] = 7_000_000

    async def serving_transfer(_transfer_id):
        return serving

    monkeypatch.setattr(clients.application, "serving_transfer", serving_transfer)
    assert (await clients._view(moving))["bytes_per_second"] == 7_000_000
    # No engine: null, never a stand-in.
    monkeypatch.setattr(clients.application, "engine", None)
    assert (await clients._view(moving))["bytes_per_second"] is None


# -- 1.0.15: the open popup's live telemetry (``ExternalClients.telemetry``) ------------------

async def test_the_live_telemetry_is_this_clients_downloading_jobs_read_now_and_writes_nothing(
        world, clients, monkeypatch):  # noqa: F811
    """The popup's 2 Hz read: each downloading job's progress, estimate and rate from their
    owners now, for this browser's own jobs only; another client's or another account's job is
    never in it, a paused job is not, and nothing is refreshed or written (no cursor moves)."""
    import external.service as external_service
    from test_v102_browser_person_controls import _person

    _repository, engine, _executor, _now = world
    mine, paused = await _send(engine, account="una"), await _send(engine, account="una")
    downloading_id, paused_id = await _browser_job(mine), await _browser_job(paused)
    async with database.get_db() as db:
        await db.execute("UPDATE torrents SET status='downloading' WHERE id=?", (int(mine.id),))
        await db.execute("UPDATE torrents SET status='paused' WHERE id=?", (int(paused.id),))
        await db.commit()
    rates = {int(mine.id): 12_940_000}
    etas = {int(mine.id): ETA}
    asked = []

    async def acquisition_progress(transfer_ids):
        asked.append(list(transfer_ids))
        return ({item: etas[item] for item in transfer_ids if item in etas},
                {item: rates[item] for item in transfer_ids if item in rates})

    monkeypatch.setattr(engine, "acquisition_progress", acquisition_progress)
    for job_id in (downloading_id, paused_id):
        await clients._refresh(job_id)
    # Another browser of the same person, and another person's browser: each its own downloading job.
    for client, account in (("c-other", "una"), ("c-bob", "bob")):
        theirs = await _send(engine, account=account)
        job_id = await _browser_job(theirs)
        async with database.get_db() as db:
            await db.execute("UPDATE torrents SET status='downloading' WHERE id=?", (int(theirs.id),))
            await db.execute("UPDATE external_jobs SET client_id=?, account_id=?, id=? WHERE id=?",
                             (client, account, f"job-{client}", job_id))
            await db.commit()
        rates[int(theirs.id)] = 1_000
        await clients._refresh(f"job-{client}")
    async with database.get_db() as db:
        # One member being fetched (as ``_plan`` projects a transfer with artifacts): its progress is read anew.
        await db.execute("""UPDATE external_jobs SET projection=json_set(projection,'$.progress',
                                json('{"basis":"members","completed_members":0,"total_members":1,"percent":0.0}'))
                            WHERE id=?""", (downloading_id,))
        await db.commit()
        before = await db.fetchall("SELECT id, revision, change_seq, refreshed_at, projection FROM external_jobs ORDER BY id")

    opened = []
    real_get_db = external_service.get_db

    def counted_get_db(*args, **kwargs):
        opened.append(1)
        return real_get_db(*args, **kwargs)

    monkeypatch.setattr(external_service, "get_db", counted_get_db)
    asked.clear()                                                            # the setup's refreshes asked too
    answer = await clients.telemetry(_person("una"))
    assert [job["id"] for job in answer["jobs"]] == [downloading_id]          # never paused, another client's or account's
    (live,) = answer["jobs"]
    assert (live["bytes_per_second"], live["estimate"]) == (
        12_940_000, {"seconds": 90, "held": False, "estimated": False, "indeterminate": False})
    # The view's own progress, its primary figure read now (``effective_progress``, its one owner).
    assert {key: live["progress"][key] for key in ("basis", "total_members", "percent")} == {
        "basis": "members", "total_members": 1, "percent": 0.0}
    assert {"percent", "source", "estimated"} <= set(live["progress"]["effective"])
    assert asked == [[int(mine.id)]]                                         # one read of the owner for all of them
    # The figures move; the next read says so, and still writes nothing.
    rates[int(mine.id)] = 155_000_000
    assert (await clients.telemetry(_person("una")))["jobs"][0]["bytes_per_second"] == 155_000_000
    monkeypatch.setattr(external_service, "get_db", real_get_db)
    async with database.get_db() as db:
        after = await db.fetchall("SELECT id, revision, change_seq, refreshed_at, projection FROM external_jobs ORDER BY id")
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    # This owner's own connections per read: the jobs-and-transfers query, then the one serving
    # transfer's progress read (core's serving, facts and material reads open their own; the whole
    # read's work is measured in the test below).
    assert len(opened) == 2 * 2
    # The other person's browser sees only its own (here: the copy of the same transfer).
    assert [job["id"] for job in (await clients.telemetry(_person("bob")))["jobs"]] == ["job-c-bob"]
    # No engine: the jobs and progress, no estimate or rate (never a stand-in).
    monkeypatch.setattr(clients.application, "engine", None)
    (bare,) = (await clients.telemetry(_person("una")))["jobs"]
    assert (bare["estimate"], bare["bytes_per_second"]) == (None, None)


async def test_the_live_telemetry_answers_every_downloading_job_and_its_work_follows_the_serving_transfers(
        world, clients, monkeypatch):  # noqa: F811
    """B03: one transfer may serve any number of a client's jobs (a repeated send, a consolidation),
    so the answer is never cut at a transfer-concurrency figure: every downloading job is in it
    (here 72, more than the former cap of 50). Its database work follows the distinct serving
    transfers, not the jobs: measured end to end (every connection and statement, whichever module
    opens it, the real engine's estimate and rate included), 70 more jobs on one transfer add none."""
    from db.database import _DbConnection
    from test_v102_browser_person_controls import _person

    _repository, engine, _executor, _now = world
    first, second = await _send(engine, account="una"), await _send(engine, account="una")
    ids = [await _browser_job(first), await _browser_job(second)]
    async with database.get_db() as db:
        for transfer in (first, second):
            await db.execute("UPDATE torrents SET status='downloading' WHERE id=?", (int(transfer.id),))
        await db.commit()
    for job_id in ids:
        await clients._refresh(job_id)
    async with database.get_db() as db:
        await db.execute("""UPDATE external_jobs SET projection=json_set(projection,'$.reason','downloading','$.progress',
                                json('{"basis":"members","completed_members":0,"total_members":1,"percent":0.0}'))""")
        await db.commit()

    async def clone(job_id: str, count: int) -> list[str]:
        """``count`` more jobs of this client served by ``job_id``'s transfer: each its own demand on it."""
        made = []
        async with database.get_db() as db:
            job = await db.fetchone("SELECT * FROM external_jobs WHERE id=?", (job_id,))
            demand = await db.fetchone("SELECT * FROM transfer_demands WHERE id=?", (job["demand_id"],))
            top = (await db.fetchone("SELECT MAX(change_seq) AS top FROM external_jobs"))["top"]
            for index in range(count):
                new_demand = {**demand, "id": f"{demand['id']}-copy{index}"}
                for column in ("idempotency_key", "request_key"):
                    if column in new_demand and new_demand[column] is not None:
                        new_demand[column] = f"{new_demand[column]}-copy{index}"
                await db.execute(f"INSERT INTO transfer_demands ({','.join(new_demand)}) VALUES ({','.join('?' * len(new_demand))})",
                                 tuple(new_demand.values()))
                new_job = {**job, "id": f"{job_id}-copy{index}", "demand_id": new_demand["id"],
                           "reserved_demand_id": new_demand["id"], "delivery_id": f"{job['delivery_id']}-copy{index}", "idempotency_key": f"{job['idempotency_key']}-copy{index}",
                           "change_seq": top + 1 + index}
                await db.execute(f"INSERT INTO external_jobs ({','.join(new_job)}) VALUES ({','.join('?' * len(new_job))})",
                                 tuple(new_job.values()))
                made.append(new_job["id"])
            await db.commit()
        return made

    async def measured():
        """One read, with every connection opened and statement run anywhere during it."""
        counts = {"connections": 0, "statements": 0}
        real = {name: getattr(_DbConnection, name) for name in ("__init__", "execute", "executemany", "fetchall", "fetchone")}

        def counting(name):
            async def method(self, *args, **kwargs):
                counts["statements"] += 1
                return await real[name](self, *args, **kwargs)
            return method

        def init(self, *args, **kwargs):
            counts["connections"] += 1
            real["__init__"](self, *args, **kwargs)

        monkeypatch.setattr(_DbConnection, "__init__", init)
        for name in ("execute", "executemany", "fetchall", "fetchone"):
            monkeypatch.setattr(_DbConnection, name, counting(name))
        try:
            answer = await clients.telemetry(_person("una"))
        finally:
            for name, method in real.items():
                monkeypatch.setattr(_DbConnection, name, method)
        return answer, counts

    asked = []
    real_progress = engine.acquisition_progress

    async def acquisition_progress(transfer_ids):
        asked.append(list(transfer_ids))
        return await real_progress(transfer_ids)                        # the real owner: its own reads counted

    monkeypatch.setattr(engine, "acquisition_progress", acquisition_progress)
    two, base = await measured()
    assert sorted(job["id"] for job in two["jobs"]) == sorted(ids)
    # One serving transfer fewer (its job paused): the per-transfer share of the work.
    async def reason(job_id, value):
        async with database.get_db() as db:
            await db.execute("UPDATE external_jobs SET projection=json_set(projection,'$.reason',?) WHERE id=?", (value, job_id))
            await db.commit()
    await reason(ids[1], "paused")
    one_answer, one = await measured()
    assert [job["id"] for job in one_answer["jobs"]] == [ids[0]]
    await reason(ids[1], "downloading")
    per_transfer = {key: base[key] - one[key] for key in base}
    fixed = {key: one[key] - per_transfer[key] for key in base}
    print(f"B03 fixed {fixed}; per serving transfer {per_transfer}")
    before = await database_rows()
    copies = await clone(ids[0], 70)
    asked.clear()
    many, cost = await measured()
    assert sorted(job["id"] for job in many["jobs"]) == sorted(ids + copies)           # all 72, none cut
    assert len(many["jobs"]) == 72
    shared = {job["id"]: job for job in many["jobs"]}
    for copy in copies:                                                                  # each the one transfer's figures
        assert {key: shared[copy][key] for key in ("progress", "estimate", "bytes_per_second")} == \
            {key: shared[ids[0]][key] for key in ("progress", "estimate", "bytes_per_second")}
    assert asked == [[int(first.id), int(second.id)]]                                    # each serving transfer once
    assert cost == base                                                                  # 70 more jobs: no more work
    print(f"B03 telemetry cost per read: 2 jobs/2 transfers {base}; 72 jobs/2 transfers {cost}")
    assert await database_rows() == before + 70                                          # read only: only the copies added


async def database_rows() -> int:
    async with database.get_db() as db:
        return (await db.fetchone("SELECT COUNT(*) AS n FROM external_jobs"))["n"]
