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
