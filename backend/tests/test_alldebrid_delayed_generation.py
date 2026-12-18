"""DP 1.0.18 C2: an AllDebrid delayed hoster-link generation holds no shared capacity.

``link/unlock`` may answer a hoster link with the id of a generation AllDebrid
runs instead of a link. That wait is AllDebrid's own resource on core's existing
preparation contract (``PREPARING`` + the resource poll), never a loop inside a
provider call: no resolution slot, no execution-cycle lock, no admitted
application operation is held while AllDebrid generates. The generation id is
persisted on the resource, so every poll, retry and restart reads the SAME
generation -- one unlock per generation.

DP 1.0.18 L1: a generation a REFRESH starts (a running link expired) is core's
refresh preparation (``CandidateRefreshContinuation``): persisted on the
artifact's own recovery state, waited out at core's cadence off every shared
resource, continued after restart/pause/Retry without a second unlock, and
resumed automatically on the same artifact -- or failed truthfully at core's
deadline.

Real engine, repository, AllDebrid provider and the REAL ``AllDebridService``
``unlock_link`` / ``delayed_link``; only AllDebrid's HTTP ``_post`` and the
executor are fakes, with controlled clocks. The client module's
``asyncio.sleep`` is replaced by a wait that never ends, so any in-call wait
(the former 120 x 5 s loop) shows as a bounded test failure, never real minutes.
"""
from __future__ import annotations

import asyncio
import types
from dataclasses import replace

import pytest

import db.database as database
import test_early_source_identification as E
from integrations.runtime_state import ProviderRuntimeStateStore
from providers.alldebrid import client as ad_client
from providers.alldebrid.client import AllDebridAPIError, AllDebridService, delayed_address, parse_delayed_address
from providers.alldebrid.host_runtime import AllDebridHostMaintenance
from providers.alldebrid.provider import AllDebridProvider
from providers.alldebrid.translation import delayed_resource
from providers.general_http.provider import GeneralHttpProvider
from services.maintenance_gate import ApplicationMaintenanceBusy, ApplicationMaintenanceGate
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, Domain, NormalizedError, Retryability, Stage, TransferError
from transfers.models import (
    ExecutionObservation, ExecutionState, ResourceState, TransferCandidate, TransferProgress, TransferRequest,
)
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

pytestmark = pytest.mark.asyncio

BOUND = 5.0          # real seconds any one engine pass may take here; an in-call wait never ends


class Generations(E.Hosters):
    """AllDebrid's hoster-link HTTP surface. A link in ``delayed`` answers
    ``link/unlock`` with a generation id (the documented ``delayed`` shape,
    nothing more); ``link/delayed`` answers status 1 until the test marks the
    generation ``ready`` (status 2 + link) or ``failed`` (status 3)."""

    def __init__(self):
        super().__init__()
        self.delayed, self.ready, self.failed, self.unknown = set(), set(), set(), set()
        self.posts = []

    async def unlock_link(self, link):
        self.unlocks.append(link)
        return await AllDebridService.unlock_link(self, link)

    async def delayed_link(self, delayed_id):
        return await AllDebridService.delayed_link(self, delayed_id)

    def polls(self, link=None):
        return [value for endpoint, value in self.posts
                if endpoint == "link/delayed" and (link is None or value.split("~")[0] == f"job-{link}")]

    async def _post(self, version, endpoint, data):
        self.posts.append((endpoint, data.get("link") or data.get("id")))
        if endpoint == "link/unlock":
            link = data["link"]
            name, size = self.files[link]
            if link in self.delayed:
                # Every generation AllDebrid starts has its own id: the first
                # for a link is ``job-<link>``, later ones ``job-<link>~<n>``.
                started = sum(1 for kind, value in self.posts if kind == "link/unlock" and value == link)
                return {"delayed": f"job-{link}" if started == 1 else f"job-{link}~{started}"}
            return {"link": f"https://dl.example.org/{len(self.unlocks)}/{name}", "filename": name, "filesize": size}
        if endpoint == "link/delayed":
            link = data["id"].removeprefix("job-").split("~")[0]
            if link in self.unknown or data["id"] in self.unknown:
                raise AllDebridAPIError("DELAYED_INVALID_ID", "unknown")
            if link in self.failed:
                return {"status": 3, "time_left": 0}
            if link in self.ready:
                return {"status": 2, "time_left": 0, "link": f"https://dl.example.org/gen/{self.files[link][0]}"}
            return {"status": 1, "time_left": 60}
        raise AssertionError(endpoint)


@pytest.fixture(autouse=True)
def no_in_call_wait(monkeypatch):
    """Any provider-call wait blocks forever: the old loop cannot pass by sleeping."""
    async def forever(_seconds):
        await asyncio.Event().wait()
    monkeypatch.setattr(ad_client, "asyncio",
                        types.SimpleNamespace(sleep=forever, TimeoutError=asyncio.TimeoutError))


async def build(tmp_path, monkeypatch, name, *, client=None, clock=None, concurrency=3, db=True):
    if db:
        monkeypatch.setattr(database, "DB_PATH", tmp_path / name)
        await database.init_db()
    client = client or Generations()
    clock = clock or E.Clock()
    repository = TransferRepository()
    registry = IntegrationRegistry()
    alldebrid = AllDebridProvider(client=client)
    alldebrid._clock = clock
    executor = E.HttpExecutor(repository.authorize_execution)
    registry.register_provider(alldebrid)
    registry.register_provider(GeneralHttpProvider())
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "downloads"), clock=clock,
                            policy=TransferPolicy(max_active_executions=1, resolution_concurrency=concurrency))
    await engine.initialize()
    store = ProviderRuntimeStateStore()
    await store.start()
    maintenance = AllDebridHostMaintenance(store, clock=E.Clock())
    maintenance.bind(alldebrid, initial=True)
    await maintenance.start()
    await maintenance.maintain()
    return types.SimpleNamespace(client=client, clock=clock, repository=repository, engine=engine,
                                 provider=alldebrid, executor=executor, maintenance=maintenance)


async def bounded(awaitable):
    return await asyncio.wait_for(awaitable, BOUND)


async def resolve(world, passes=1):
    """The resolution cycle that unlocks. (Until AUDIT-1.0.18 R1-2 a first
    cycle was AllDebrid's early identification, ``link/infos``, and the second
    unlocked; AllDebrid no longer identifies, so the first cycle unlocks.)"""
    for _ in range(passes):
        await bounded(world.engine.resolve_pending())


async def advance(world, seconds=31.0, passes=1):
    for _ in range(passes):
        world.clock.value += seconds
        await bounded(world.engine.resolve_pending())


def delayed(world, host, path, name, size=1000):
    url = E.link(host, path)
    world.client.files[url] = (name, size)
    world.client.delayed.add(url)
    return url


@pytest.mark.parametrize("concurrency,pending", [(1, 1), (3, 3), (3, 5)])
async def test_pending_generations_hold_no_resolution_slot(tmp_path, monkeypatch, concurrency, pending):
    """D1/D2: generations pending in every slot (and beyond) never block an
    independent link of any provider host."""
    world = await build(tmp_path, monkeypatch, f"slots-{concurrency}-{pending}.sqlite3", concurrency=concurrency)
    links = [delayed(world, E.HOSTS[0], f"d{index}", f"delayed{index}.rar", 1000 + index) for index in range(pending)]
    transfers = [await E.submit(world.engine, url) for url in links]
    independent = E.link(E.HOSTS[1], "b")
    world.client.files[independent] = ("independent.rar", 4242)
    other = await E.submit(world.engine, independent)

    await resolve(world)

    assert independent in world.client.unlocks
    assert (await E.only_request(world.repository, other.id)).state in {"materializing", "resolved"}
    for transfer, url in zip(transfers, links):
        record = await E.only_request(world.repository, transfer.id)
        assert record.state == "waiting" and record.resource is not None
        assert world.client.unlocks.count(url) == 1


async def test_one_unlock_per_generation_across_polls_and_restart(tmp_path, monkeypatch):
    world = await build(tmp_path, monkeypatch, "restart.sqlite3")
    url = delayed(world, E.HOSTS[0], "r", "restart.rar", 5000)
    transfer = await E.submit(world.engine, url)
    await resolve(world)
    await advance(world, passes=2)
    assert len(world.client.polls(url)) == 2                      # one read per core poll, no loop
    root = await E.only_request(world.repository, transfer.id)
    assert root.state == "waiting"

    # A new process: a fresh provider and engine on the same durable state,
    # the same AllDebrid account (client) and time.
    restarted = await build(tmp_path, monkeypatch, "restart.sqlite3", client=world.client, clock=world.clock, db=False)
    world.client.ready.add(url)
    await advance(restarted, passes=3)
    await bounded(restarted.engine.tick())

    assert world.client.unlocks.count(url) == 1                    # the persisted id was read, never re-unlocked
    assert len(world.client.polls(url)) >= 3
    (artifact,) = await restarted.repository.artifacts(transfer.id)
    candidate = artifact.candidates[artifact.selected]
    assert candidate.endpoints[0].address == "https://dl.example.org/gen/restart.rar"
    assert candidate.name == "r" and candidate.expected_bytes in {0, 5000}
    assert candidate.source_identity.key == E.HOSTS[0]
    assert parse_delayed_address(candidate.refresh_request.payload) == (f"job-{url}", url)


@pytest.mark.parametrize("ending", ["failed", "deadline", "unknown"])
async def test_an_ended_generation_is_a_typed_failure_never_unmapped(tmp_path, monkeypatch, ending):
    world = await build(tmp_path, monkeypatch, f"end-{ending}.sqlite3")
    url = delayed(world, E.HOSTS[0], "x", "ended.rar")
    transfer = await E.submit(world.engine, url)
    await resolve(world)
    if ending == "failed":
        world.client.failed.add(url)
        step = 31.0
    elif ending == "unknown":
        world.client.unknown.add(url)
        step = 31.0
    else:
        step = 601.0      # the persisted deadline, measured from the unlock that started it
    await advance(world, step)

    record = await E.only_request(world.repository, transfer.id)
    expected = {"failed": Category.RESOLUTION_FAILED, "deadline": Category.RESOLUTION_TEMPORARILY_FAILED,
                "unknown": Category.CANDIDATE_EXPIRED}[ending]
    assert record.error is not None and record.error.category == expected
    assert record.error.retryability == Retryability.AFTER_RERESOLUTION
    assert world.client.unlocks.count(url) == 1


async def test_pause_during_generation_stops_polling(tmp_path, monkeypatch):
    world = await build(tmp_path, monkeypatch, "pause.sqlite3")
    url = delayed(world, E.HOSTS[0], "p", "paused.rar")
    transfer = await E.submit(world.engine, url)
    await resolve(world)
    await advance(world)
    polled = len(world.client.polls(url))
    assert polled == 1

    await bounded(world.engine.pause(transfer.id))
    world.client.ready.add(url)
    await advance(world, passes=3)

    assert len(world.client.polls(url)) == polled
    assert (await E.only_request(world.repository, transfer.id)).state == "waiting"
    assert world.client.unlocks.count(url) == 1


async def test_maintenance_admission_is_not_held_by_a_pending_generation(tmp_path, monkeypatch):
    """Composed as ``application/service.py`` runs the resolution cycle: inside
    an admitted application operation."""
    world = await build(tmp_path, monkeypatch, "maintenance.sqlite3")
    delayed(world, E.HOSTS[0], "m", "maintenance.rar")
    await E.submit(world.engine, E.link(E.HOSTS[0], "m"))
    assert not world.client.unlocks                         # the unlock is the admitted cycle's own
    admission = ApplicationMaintenanceGate(drain_seconds=2.0)

    async def service_cycle():
        async with admission.operation():
            return await world.engine.resolve_pending()
    cycle = asyncio.create_task(service_cycle())
    for _ in range(int(BOUND * 100)):
        if world.client.unlocks:
            break
        await asyncio.sleep(0.01)
    assert world.client.unlocks
    try:
        async with admission.maintenance():
            admitted = True
    except ApplicationMaintenanceBusy:
        admitted = False
    finally:
        cycle.cancel()
    assert admitted
    assert cycle.done() or cycle.cancelled()


async def recovery(world, transfer_id):
    (artifact,) = await world.repository.artifacts(transfer_id)
    return artifact, await world.repository.recovery_context(artifact.id)


async def test_an_interactive_submission_settles_a_generation_as_one_file(tmp_path, monkeypatch):
    """The web UI submits links ``interactive``: a generation states its one
    file from the unlock on, so selection settles as a single file and the
    member fans out in the same pass that sees the link generated -- no
    manifest-acquisition grace, no manifest-timeout decision."""
    from db.database import get_db
    world = await build(tmp_path, monkeypatch, "interactive.sqlite3")
    url = delayed(world, E.HOSTS[0], "i", "interactive.rar", 4096)
    transfer = await world.engine.submit(
        (TransferRequest("https", url, "i", selection_mode="interactive"),), name="i", deduplicate=False)
    await resolve(world)
    await advance(world)
    assert len(await world.repository.requests(transfer.id)) == 1     # still generating: nothing fanned out

    world.client.ready.add(url)
    await advance(world)

    requests = await world.repository.requests(transfer.id)
    assert len(requests) == 2                                          # the member, in the same pass
    member = next(record for record in requests if record.parent_id is not None)
    assert parse_delayed_address(member.request.payload) == (f"job-{url}", url)
    async with get_db() as db:
        rows = await db.fetchall("SELECT decision, decision_reason FROM transfer_file_selections")
    assert [(row["decision"], row["decision_reason"]) for row in rows] == [("all", "single_file")]
    assert world.client.unlocks.count(url) == 1


async def test_a_member_whose_generation_is_gone_is_described_for_issuance_without_an_unlock():
    """N-r2-2 at the provider: a member whose generation AllDebrid no longer
    knows is answered with its durable form (transient material + refresh
    identity), not a re-unlock that would then spend the member's resolution
    budget waiting; the material is issued when it executes (``refresh``)."""
    clock = E.Clock()
    client = Generations()
    provider = AllDebridProvider(client=client)
    provider._clock = clock
    url = E.link(E.HOSTS[0], "n")
    client.files[url] = ("gone.rar", 9)
    # A member AllDebrid's own manifest produced, as core hands it over: its
    # provenance and its parent resource (AUDIT-1.0.18 R1-1).
    member = TransferRequest("https", delayed_address("job-old", url), "gone.rar", preferred_provider="alldebrid",
                             producer="alldebrid")
    client.unknown.add("old")                                          # AllDebrid no longer knows job-old

    described = await provider.resolve(replace(member, produced_from=delayed_resource(
        "job-old", url, deadline=0.0, name="gone.rar", size=9)))

    assert client.unlocks == []
    (candidate,) = described.candidates
    assert candidate.endpoints[0].transient and not candidate.endpoints[0].address
    assert candidate.refresh_request == member and candidate.source_identity.key == E.HOSTS[0]


async def test_a_refresh_is_one_unlock_and_its_preparation_is_read_never_restarted():
    """The provider half of the refresh preparation contract: ``refresh``
    unlocks once and answers a delayed generation as PREPARING on its
    resource with AllDebrid's bound; ``refresh_prepared`` reads that resource
    once per call; nothing is remembered between calls, so a resolution of the
    same link (another transfer) is never answered from it (N-r2-1)."""
    clock = E.Clock()
    client = Generations()
    provider = AllDebridProvider(client=client)
    provider._clock = clock
    url = E.link(E.HOSTS[0], "g")
    client.files[url] = ("generated.rar", 77)
    client.delayed.add(url)
    request = TransferRequest("https", url, "g")
    candidate = TransferCandidate("generated.rar", (), 77, provider_id="alldebrid", refresh_request=request)

    pending = await provider.refresh(candidate)
    assert pending.state == ResourceState.PREPARING and not pending.candidates and pending.error is None
    assert pending.preparation_deadline_seconds == 600.0
    resource = pending.observation.resource
    still = await provider.refresh_prepared(candidate, resource)
    assert still.state == ResourceState.PREPARING and still.observation.resource == resource

    # Another transfer resolving the same link: its own unlock, its own durable generation.
    other = await provider.resolve(TransferRequest("https", url, "g"))
    assert other.state == ResourceState.PREPARING and other.observation.resource.context["delayed"] != "job-" + url

    client.ready.add(url)
    refreshed = await provider.refresh_prepared(candidate, resource)
    assert client.unlocks == [url, url]                                # the refresh's one + the other transfer's
    assert refreshed.candidates[0].id == candidate.id
    assert refreshed.candidates[0].endpoints[0].address == "https://dl.example.org/gen/generated.rar"
    client.failed.add(url)
    with pytest.raises(TransferError) as ended:
        await provider.refresh_prepared(candidate, resource)
    assert ended.value.error.category == Category.RESOLUTION_FAILED


# ---------------------------------------------------------------------------
# DP 1.0.18 L1: an expired link whose replacement AllDebrid generates with a
# delay -- core's refresh preparation, end to end (real engine, repository,
# provider and AllDebrid client; controlled clock).
# ---------------------------------------------------------------------------

GENERATED = "https://dl.example.org/gen/{}"


async def running(world, path="f", name="refresh.rar", size=5000):
    """A transfer whose immediately unlocked link is being written."""
    url = E.link(E.HOSTS[0], path)
    world.client.files[url] = (name, size)
    owner = await E.submit(world.engine, url)
    await E.ticks(world.engine)
    (artifact,) = await world.repository.artifacts(owner.id)
    assert world.executor.jobs[artifact.execution.attempt_id].state == ExecutionState.RUNNING
    return url, owner, artifact


def expire(world, artifact, url, *, delayed=True):
    """The running link expires; AllDebrid regenerates it with a delay (or at once)."""
    if delayed:
        world.client.delayed.add(url)
    job = world.executor.jobs[artifact.execution.attempt_id]
    world.executor.jobs[artifact.execution.attempt_id] = ExecutionObservation(
        job.handle, ExecutionState.FAILED, TransferProgress(4, 1, 0),
        NormalizedError(Domain.NETWORK, Category.CANDIDATE_EXPIRED, Stage.EXECUTION, Retryability.AFTER_RERESOLUTION))


async def passes(world, count=1, step=31.0):
    """Scheduler passes on the controlled clock; each is bounded (no provider
    call may wait) and leaves the execution-cycle lock free."""
    for _ in range(count):
        world.clock.value += step
        await bounded(world.engine.tick())
        assert not world.engine._execution_cycle_lock.locked()


async def preparing(world, transfer_id):
    artifact, context = await recovery(world, transfer_id)
    return artifact.state == "refresh_pending" and context.get("quiescence_reason") == "provider_preparing"


async def until_preparing(world, transfer_id, limit=3):
    for _ in range(limit):
        if await preparing(world, transfer_id):
            return
        await passes(world, step=1.0)
    assert await preparing(world, transfer_id)


async def attempts(state=None):
    from db.database import get_db
    async with get_db() as db:
        rows = await db.fetchall("SELECT state,error FROM resolution_attempts ORDER BY rowid")
    return [row for row in rows if state is None or row["state"] == state]


async def destination(world, artifact):
    state = await world.repository.material_state(artifact.id)
    return None if state is None else (state.material_generation, state.valid, state.destination)


async def assert_resumed(world, transfer_id, artifact, before, url, *, executor=None):
    """Exactly the one original artifact, its destination and material
    intact, now writing the generated link."""
    executor = executor or world.executor
    (current,) = await world.repository.artifacts(transfer_id)
    assert current.id == artifact.id
    name = world.client.files[url][0]
    assert current.candidates[current.selected].endpoints[0].address == GENERATED.format(name)
    assert current.execution is not None
    assert executor.jobs[current.execution.attempt_id].state == ExecutionState.RUNNING
    assert executor._addresses[current.execution.attempt_id] == GENERATED.format(name)
    assert (executor.jobs[current.execution.attempt_id].handle.correlation["destination"]
            == before["target"])
    assert await destination(world, current) == before["material"]
    _artifact, context = await recovery(world, transfer_id)
    assert context.get("quiescence_reason") is None and not context.get("refresh_inflight_attempt_id")


async def before_expiry(world, artifact):
    job = world.executor.jobs[artifact.execution.attempt_id]
    return {"target": job.handle.correlation["destination"], "material": await destination(world, artifact)}


async def test_regression_an_expired_link_regenerated_with_a_delay_resumes_without_the_operator(tmp_path, monkeypatch):
    """The L1 regression, by outcome only: before L1 the delayed answer spent
    the epoch's one refresh and the artifact parked for the operator
    (``recovery_exhausted`` / ``operator_retry``) although AllDebrid finished
    moments later. Now it is never parked and resumes by itself."""
    world = await build(tmp_path, monkeypatch, "l1-regression.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    expire(world, artifact, url)
    await passes(world, count=3)
    _current, context = await recovery(world, owner.id)
    assert context.get("quiescence_reason") != "recovery_exhausted", context.get("quiescence_reason")
    world.client.ready.add(url)
    await passes(world, count=3)
    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == 2


async def test_a_delayed_refresh_resumes_automatically_holding_nothing_while_it_waits(tmp_path, monkeypatch):
    """Outcomes 1, 2, 3, 5: the regression (an expired link regenerated with a
    delay parked at ``recovery_exhausted`` for the operator) is gone. While
    AllDebrid generates, the artifact waits in core's refresh preparation:
    no execution slot (another file runs in the only one), no resolution
    capacity (another link resolves in the only slot), no lock, no extra
    unlock, no failure counted however many polls pass -- then it resumes by
    itself, the same artifact at the same destination with its material."""
    world = await build(tmp_path, monkeypatch, "l1-resume.sqlite3", concurrency=1)
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    second = E.link(E.HOSTS[1], "second")
    world.client.files[second] = ("second.rar", 3000)
    queued = await E.submit(world.engine, second)
    await passes(world, count=4, step=1.0)
    (waiting,) = await world.repository.artifacts(queued.id)
    assert waiting.execution is None                                   # the one execution slot is taken

    expire(world, artifact, url)
    await until_preparing(world, owner.id)
    current, context = await recovery(world, owner.id)
    assert current.id == artifact.id and current.execution is None
    assert world.client.unlocks.count(url) == 2                        # the original unlock + ONE re-unlock
    from transfers.presentation_repository import recovery_presentation
    assert recovery_presentation(current.state, context)["presentation_status"] == "waiting_for_provider"
    failures = context.get("failures_since_meaningful_progress")

    await passes(world, step=1.0)
    (other,) = await world.repository.artifacts(queued.id)
    assert other.execution is not None                                 # the slot went to the other file
    third = E.link(E.HOSTS[1], "third")
    world.client.files[third] = ("third.rar", 2000)
    later = await E.submit(world.engine, third)
    await passes(world, count=2, step=1.0)                             # its identification turn, then its unlock
    assert third in world.client.unlocks                               # the one resolution slot is free

    await passes(world, count=8)                                       # ~4 min: far past any retry budget
    current, context = await recovery(world, owner.id)
    assert await preparing(world, owner.id)
    assert context.get("failures_since_meaningful_progress") == failures
    assert world.client.unlocks.count(url) == 2
    assert len(world.client.polls(url)) >= 8                           # one read per core poll, no loop
    assert len(await attempts("preparing")) == 1

    world.client.ready.add(url)
    for other_transfer in (queued, later):                             # free the one slot
        await world.engine.pause(other_transfer.id)
    await passes(world, count=3)

    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == 2
    assert not await attempts("preparing")


async def test_restart_and_provider_reinstantiation_continue_the_same_generation(tmp_path, monkeypatch):
    """Outcome 4: the preparation is durable core state. A new process (new
    engine, new provider instance) on the same database reads the SAME
    generation -- no second unlock -- and resumes the same artifact."""
    world = await build(tmp_path, monkeypatch, "l1-restart.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    expire(world, artifact, url)
    await until_preparing(world, owner.id)
    await passes(world, count=2)
    polled = len(world.client.polls(url))

    restarted = await build(tmp_path, monkeypatch, "l1-restart.sqlite3", client=world.client,
                            clock=world.clock, db=False)
    assert restarted.provider is not world.provider
    await passes(restarted, count=2)
    assert await preparing(restarted, owner.id)
    assert len(world.client.polls(url)) > polled                      # the persisted generation is read
    world.client.ready.add(url)
    await passes(restarted, count=2)

    assert world.client.unlocks.count(url) == 2
    await assert_resumed(restarted, owner.id, artifact, before, url, executor=restarted.executor)


async def test_pause_resume_and_operator_retry_never_start_a_second_generation(tmp_path, monkeypatch):
    """Outcome 4: Pause stops the reads, Resume continues the same
    generation, an operator Retry while AllDebrid still generates keeps
    waiting on it (no unlock, no second artifact); once generated it resumes."""
    world = await build(tmp_path, monkeypatch, "l1-pause.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    expire(world, artifact, url)
    await until_preparing(world, owner.id)

    await bounded(world.engine.pause(owner.id))
    polled = len(world.client.polls(url))
    await passes(world, count=3)
    assert len(world.client.polls(url)) == polled                     # paused: nothing is read
    await bounded(world.engine.resume(owner.id))
    await passes(world, count=2)
    assert len(world.client.polls(url)) > polled
    assert await preparing(world, owner.id)

    assert await bounded(world.engine.retry(owner.id))
    await passes(world, count=2)
    assert await preparing(world, owner.id)                           # Retry before it is generated: still waiting
    assert world.client.unlocks.count(url) == 2
    assert len(await world.repository.requests(owner.id)) == 1        # the root was never re-resolved or decomposed

    world.client.ready.add(url)
    await passes(world, count=2)
    assert world.client.unlocks.count(url) == 2
    await assert_resumed(world, owner.id, artifact, before, url)


async def test_cancel_during_preparation_ends_it(tmp_path, monkeypatch):
    world = await build(tmp_path, monkeypatch, "l1-cancel.sqlite3")
    url, owner, artifact = await running(world)
    expire(world, artifact, url)
    await until_preparing(world, owner.id)
    await bounded(world.engine.cancel(owner.id))
    polled = len(world.client.polls(url))
    world.client.ready.add(url)
    await passes(world, count=3)
    assert len(world.client.polls(url)) == polled
    assert world.client.unlocks.count(url) == 2
    assert (await world.repository.get(owner.id)).state.value == "cancelled"


async def test_the_core_deadline_ends_a_preparation_as_a_typed_failure(tmp_path, monkeypatch):
    """Outcome 3: bounded. A generation still running at core's deadline (the
    provider-stated 600 s from the re-unlock) fails the refresh with a typed
    error recorded on its attempt; the artifact reaches the operator, the
    generation is never read again and nothing unlocks anew by itself."""
    world = await build(tmp_path, monkeypatch, "l1-deadline.sqlite3")
    url, owner, artifact = await running(world)
    expire(world, artifact, url)
    await until_preparing(world, owner.id)
    world.executor.start_errors.extend([NormalizedError(
        Domain.NETWORK, Category.CANDIDATE_EXPIRED, Stage.EXECUTION, Retryability.AFTER_RERESOLUTION)] * 4)
    await passes(world, count=24)                                      # 744 s > 600 s
    current, context = await recovery(world, owner.id)

    (ended,) = [row for row in await attempts("failed") if row["error"]]
    from transfers import codec
    error = codec.error(ended["error"])
    assert error.category == Category.RESOLUTION_TEMPORARILY_FAILED
    assert error.retryability == Retryability.AFTER_RERESOLUTION and error.origin.value == "core"
    assert not await attempts("preparing")
    assert current.id == artifact.id and current.state == "error"
    assert context.get("quiescence_reason") == "recovery_exhausted"
    assert context.get("wake_condition") == "operator_retry"
    polled = len(world.client.polls(url))
    await passes(world, count=3)
    assert len(world.client.polls(url)) == polled
    assert world.client.unlocks.count(url) == 2


async def test_independent_transfers_of_one_url_never_answer_for_each_other(tmp_path, monkeypatch):
    """N-r2-1: one transfer's pending refresh is its own artifact's state. A
    second transfer submitting the same link resolves on its own (its own
    unlock and durable generation, a ``waiting`` root, no backoff failure),
    and each completes from its own generation."""
    world = await build(tmp_path, monkeypatch, "l1-two.sqlite3")
    url, owner, artifact = await running(world)
    expire(world, artifact, url)
    await until_preparing(world, owner.id)

    other = await E.submit(world.engine, url)
    await resolve(world)
    record = await E.only_request(world.repository, other.id)
    assert record.state == "waiting" and record.resource is not None and record.error is None
    assert record.resource.context["delayed"] == f"job-{url}~3"         # its own generation
    assert world.client.unlocks.count(url) == 3
    assert await preparing(world, owner.id)
    assert not await world.repository.artifacts(other.id)


async def test_a_regenerated_member_waits_out_preparation_beyond_its_retry_budget(tmp_path, monkeypatch):
    """N-r2-2: a member whose generation AllDebrid dropped is described for
    issuance; its re-issue answers delayed and waits in core's refresh
    preparation -- several minutes, far beyond the member's ordinary resolution
    retries -- and then runs the newly generated link. One re-unlock."""
    world = await build(tmp_path, monkeypatch, "l1-member.sqlite3")
    url = delayed(world, E.HOSTS[0], "m", "member.rar", 4096)
    transfer = await E.submit(world.engine, url)
    await resolve(world)
    answer = world.client._post

    async def forgetful(version, endpoint, data):
        # AllDebrid reports the root's generation done once, then no longer
        # knows the id: the member, resolved right after, finds it gone.
        native = await answer(version, endpoint, data)
        if endpoint == "link/delayed" and data["id"] == f"job-{url}" and native.get("status") == 2:
            world.client.unknown.add(data["id"])
            world.client.ready.discard(url)
        return native
    world.client._post = forgetful
    world.client.ready.add(url)
    await advance(world)                                               # generated: the member fans out
    assert len(await world.repository.requests(transfer.id)) == 2

    await until_preparing(world, transfer.id, limit=4)                 # member described, materialized, issued
    (artifact,) = await world.repository.artifacts(transfer.id)
    assert world.client.unlocks.count(url) == 2                        # the root's + ONE re-issue
    await passes(world, count=10)                                      # 310 s of preparation
    assert await preparing(world, transfer.id)
    member = next(item for item in await world.repository.requests(transfer.id) if item.parent_id is not None)
    assert member.state != "failed"

    world.client.ready.add(url)
    await passes(world, count=2)
    (current,) = await world.repository.artifacts(transfer.id)
    assert current.id == artifact.id
    assert current.candidates[current.selected].endpoints[0].address == GENERATED.format("member.rar")
    assert world.executor.jobs[current.execution.attempt_id].state == ExecutionState.RUNNING
    assert world.client.unlocks.count(url) == 2


async def _failed_refresh_then_retry(world, url, owner, artifact):
    """An immediate refresh fails with a provider error (failing the root
    request); the operator retries once the hoster link is regenerated only
    with a delay, while the old link stays expired. Returns the unlock count
    before the Retry."""
    answer = world.client._post
    failing = {"on": True}

    async def unlock_fails(version, endpoint, data):
        if endpoint == "link/unlock" and failing["on"]:
            world.client.posts.append((endpoint, data["link"]))
            raise AllDebridAPIError("LINK_ERROR", "temporary")
        return await answer(version, endpoint, data)
    world.client._post = unlock_fails
    expire(world, artifact, url, delayed=False)
    await passes(world, count=8)
    (root,) = await world.repository.requests(owner.id)
    assert root.state == "failed"                                      # the refresh's error failed the root request
    current, context = await recovery(world, owner.id)
    assert current.state == "error" and context.get("wake_condition") == "operator_retry"
    unlocked = world.client.unlocks.count(url)
    failing["on"] = False
    world.client.delayed.add(url)                                      # the Retry's unlock answers delayed
    world.executor.start_errors.extend([NormalizedError(                # ...and the old link stays expired
        Domain.NETWORK, Category.CANDIDATE_EXPIRED, Stage.EXECUTION, Retryability.AFTER_RERESOLUTION)])
    assert await bounded(world.engine.retry(owner.id))
    return unlocked


async def test_regression_retry_after_a_failed_refresh_keeps_one_artifact(tmp_path, monkeypatch):
    """L1 round 2, by outcome only (the negative control's oracle): Retry of
    a root whose refresh failed, answered by a delayed generation, ends with
    the ONE original artifact resumed -- never a second artifact beside it."""
    world = await build(tmp_path, monkeypatch, "l1-retry-outcome.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    unlocked = await _failed_refresh_then_retry(world, url, owner, artifact)
    await passes(world, count=4, step=1.0)
    world.client.ready.add(url)
    await passes(world, count=4)
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    assert len(await world.repository.requests(owner.id)) == 1
    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == unlocked + 1


async def test_retry_after_a_failed_refresh_never_decomposes_the_materialized_root(tmp_path, monkeypatch):
    """L1 round 2 (outcomes 4, 5): an immediate refresh fails with a provider
    error, which fails the root request; the operator's Retry re-resolves
    that root and AllDebrid now answers with a delayed generation. Before,
    that answer was bound to the root as its resource and its manifest fanned
    out into a SECOND artifact beside the partly written one. Now it is the
    existing artifact's refresh preparation: one artifact, same id,
    destination and partial material, one unlock for the Retry, resumed by
    itself once generated."""
    world = await build(tmp_path, monkeypatch, "l1-retry-root.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    unlocked = await _failed_refresh_then_retry(world, url, owner, artifact)
    await until_preparing(world, owner.id, limit=4)
    assert world.client.unlocks.count(url) == unlocked + 1
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    (root,) = await world.repository.requests(owner.id)
    assert root.state == "resolved" and root.resource is None          # nothing bound: never decomposed
    await passes(world, count=6)                                       # beyond the request's retry interval
    assert await preparing(world, owner.id)
    assert len(await world.repository.requests(owner.id)) == 1

    world.client.ready.add(url)
    await passes(world, count=3)
    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == unlocked + 1
    assert len(await world.repository.requests(owner.id)) == 1


async def test_regression_another_transfer_of_the_same_link_resolves_on_its_own(tmp_path, monkeypatch):
    """N-r2-1 by outcome only (the baseline control's oracle): while one
    transfer's expired link is being regenerated, another transfer of the
    same link resolves on its own -- a ``waiting`` root, no failure."""
    world = await build(tmp_path, monkeypatch, "l1-two-outcome.sqlite3")
    url, owner, artifact = await running(world)
    expire(world, artifact, url)
    await passes(world, count=3)
    other = await E.submit(world.engine, url)
    await resolve(world)
    record = await E.only_request(world.repository, other.id)
    assert record.error is None and record.state == "waiting"


async def reservation(artifact_id):
    from db.database import get_db
    async with get_db() as db:
        row = await db.fetchone("SELECT continuation_reservation_expires_at AS r FROM download_files WHERE id=?",
                                (artifact_id,))
    return row["r"]


def reserved_on_entry(world, name):
    """The artifact enters its preparation while it holds a continuation
    reservation (an operator switch's activation writes one: now + 300 s)."""
    original = getattr(world.repository, name)

    async def reserved(*args, **kwargs):
        from db.database import get_db
        artifact_id = args[1] if name == "hold_root_preparation" else args[0]
        async with get_db() as db:
            await db.execute("UPDATE download_files SET continuation_reservation_expires_at=? WHERE id=?",
                             (world.clock() + 300.0, artifact_id))
            await db.commit()
        return await original(*args, **kwargs)
    setattr(world.repository, name, reserved)


async def test_an_issuance_preparation_releases_a_continuation_reservation(tmp_path, monkeypatch):
    """B1 (outcome 2): an artifact holding a continuation reservation whose
    dispatch issuance answers provider-pending holds no execution slot while
    it waits: with one execution slot, another file dispatches meanwhile."""
    world = await build(tmp_path, monkeypatch, "l1-reserved-issue.sqlite3")
    url = delayed(world, E.HOSTS[0], "m", "member.rar", 4096)
    transfer = await E.submit(world.engine, url)
    await resolve(world)
    answer = world.client._post

    async def forgetful(version, endpoint, data):
        native = await answer(version, endpoint, data)
        if endpoint == "link/delayed" and data["id"] == f"job-{url}" and native.get("status") == 2:
            world.client.unknown.add(data["id"])
            world.client.ready.discard(url)
        return native
    world.client._post = forgetful
    reserved_on_entry(world, "hold_issuance_preparation")
    world.client.ready.add(url)
    await advance(world)
    await until_preparing(world, transfer.id, limit=4)                 # member issued: delayed, waiting
    (member,) = await world.repository.artifacts(transfer.id)
    assert await reservation(member.id) is None

    other = E.link(E.HOSTS[1], "other")
    world.client.files[other] = ("other.rar", 1000)
    queued = await E.submit(world.engine, other)
    await passes(world, count=3, step=1.0)
    (running_other,) = await world.repository.artifacts(queued.id)
    assert running_other.execution is not None                        # the one slot is free for it
    assert world.executor.jobs[running_other.execution.attempt_id].state == ExecutionState.RUNNING
    assert await preparing(world, transfer.id)


async def test_an_idle_root_re_resolution_waits_reserving_nothing(tmp_path, monkeypatch):
    """B1 + the idle branch: a Retry of a root whose refresh failed, while
    the only execution slot is another file's, leaves the artifact queued
    with no execution; the root's delayed answer is that artifact's
    preparation at once (one artifact, nothing bound), any continuation
    reservation it held ends, and once the slot frees it resumes from the
    one generation."""
    world = await build(tmp_path, monkeypatch, "l1-idle-root.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    second = E.link(E.HOSTS[1], "second")
    world.client.files[second] = ("second.rar", 3000)
    blocker = await E.submit(world.engine, second)
    await passes(world, count=3, step=1.0)
    answer = world.client._post
    failing = {"on": True}

    async def unlock_fails(version, endpoint, data):
        if endpoint == "link/unlock" and data["link"] == url and failing["on"]:
            world.client.posts.append((endpoint, data["link"]))
            raise AllDebridAPIError("LINK_ERROR", "temporary")
        return await answer(version, endpoint, data)
    world.client._post = unlock_fails
    expire(world, artifact, url, delayed=False)
    await passes(world, count=8)
    (root,) = await world.repository.requests(owner.id)
    assert root.state == "failed"
    (busy,) = await world.repository.artifacts(blocker.id)
    assert busy.execution is not None                                  # the one slot is the other file's
    unlocked = world.client.unlocks.count(url)

    failing["on"] = False
    world.client.delayed.add(url)
    reserved_on_entry(world, "hold_root_preparation")
    assert await bounded(world.engine.retry(owner.id))
    (queued,) = await world.repository.artifacts(owner.id)
    assert queued.state == "queued" and queued.execution is None       # idle: capacity-blocked
    await until_preparing(world, owner.id)
    assert await reservation(artifact.id) is None
    assert world.client.unlocks.count(url) == unlocked + 1
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    (root,) = await world.repository.requests(owner.id)
    assert root.state == "resolved" and root.resource is None

    third = E.link(E.HOSTS[1], "third")
    world.client.files[third] = ("third.rar", 2000)
    await bounded(world.engine.pause(blocker.id))
    queued_third = await E.submit(world.engine, third)
    await passes(world, count=3, step=1.0)
    (running_third,) = await world.repository.artifacts(queued_third.id)
    assert running_third.execution is not None                        # the waiting artifact reserves no slot
    await bounded(world.engine.pause(queued_third.id))
    world.client.ready.add(url)
    await passes(world, count=3)
    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == unlocked + 1


async def test_a_deferred_root_re_resolution_never_starts_a_second_generation(tmp_path, monkeypatch):
    """B3 (outcome 4): the Retry's root re-resolution waits for a resolution
    slot while the artifact's own refresh already started AllDebrid's
    generation. The root is then settled without asking AllDebrid again:
    one generation for the one Retry, one artifact, resumed by itself."""
    world = await build(tmp_path, monkeypatch, "l1-deferred-root.sqlite3")
    url, owner, artifact = await running(world)
    before = await before_expiry(world, artifact)
    resolving = world.engine.resolve_pending

    async def saturated():
        return frozenset()                                             # no resolution slot this cycle
    unlocked = await _failed_refresh_then_retry(world, url, owner, artifact)
    world.engine.resolve_pending = saturated
    await until_preparing(world, owner.id, limit=4)                    # the artifact's refresh went first
    assert world.client.unlocks.count(url) == unlocked + 1
    (root,) = await world.repository.requests(owner.id)
    assert root.state != "resolved"                                    # its re-resolution still owed
    world.engine.resolve_pending = resolving
    await passes(world, count=2, step=1.0)
    (root,) = await world.repository.requests(owner.id)
    assert root.state == "resolved" and root.resource is None
    assert world.client.unlocks.count(url) == unlocked + 1             # never asked again
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    world.client.ready.add(url)
    await passes(world, count=3)
    await assert_resumed(world, owner.id, artifact, before, url)
    assert world.client.unlocks.count(url) == unlocked + 1


async def _switched_to_alldebrid(tmp_path, monkeypatch, name):
    """A direct-link root resolved and written through ``general_http``
    (AllDebrid's host inventory does not list the host yet), then -- once
    AllDebrid takes the host -- switched by the operator to AllDebrid, whose
    unlock answers with a delayed generation."""
    from providers.general_http.provider import GeneralHttpProvider as Http
    from transfers.manual_route_switch import switch_root_provider

    async def unnamed(_request, _address):
        return ""
    monkeypatch.setattr(Http, "_served_name", staticmethod(unnamed))
    client = Generations()

    async def without_first_host():                                    # AllDebrid does not take it yet
        native = E.native_hosts()
        hoster = native["hosts"]["hosters"]
        hoster["domains"] = [E.HOSTS[1]]
        hoster["regexps"] = [hoster["regexps"][1]]
        return native
    client.get_user_hosts = without_first_host
    world = await build(tmp_path, monkeypatch, name, client=client)
    url = E.link(E.HOSTS[0], "switch.rar")
    world.client.files[url] = ("switch.rar", 5000)
    owner = await E.submit(world.engine, url)
    await E.ticks(world.engine)
    (artifact,) = await world.repository.artifacts(owner.id)
    assert artifact.candidates[artifact.selected].provider_id == "general_http"
    assert world.executor.jobs[artifact.execution.attempt_id].state == ExecutionState.RUNNING
    before = await before_expiry(world, artifact)

    del client.get_user_hosts                                          # AllDebrid now takes the host too
    world.maintenance._clock.value += 2 * 86400.0                     # its next host-inventory refresh
    await world.maintenance.maintain()
    world.client.delayed.add(url)
    await bounded(switch_root_provider(world.engine, owner.id, "alldebrid", expected_provider_id="general_http"))
    return world, url, owner, artifact, before


async def test_a_root_switched_to_alldebrid_lands_its_delayed_link_on_the_same_artifact(tmp_path, monkeypatch):
    """B4 (outcome 5): a direct-link root materialized and written through
    another provider is switched by the operator to AllDebrid, which answers
    with a delayed generation. The answer is the request's own preparation,
    never bound (no member, no second artifact); once generated, the switch
    lands on the SAME artifact (id, destination) through the ordinary
    landing owner, writing AllDebrid's generated link. One unlock."""
    world, url, owner, artifact, before = await _switched_to_alldebrid(tmp_path, monkeypatch, "l1-switch.sqlite3")
    for _ in range(4):
        await passes(world, step=1.0)
    assert world.client.unlocks.count(url) == 1
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    assert len(await world.repository.requests(owner.id)) == 1         # never decomposed
    assert len(await attempts("preparing")) == 1                       # the request's own preparation
    await passes(world, count=4)                                       # ~2 min of generation
    assert world.client.unlocks.count(url) == 1 and len(world.client.polls(url)) >= 4
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]

    world.client.ready.add(url)
    await passes(world, count=4)
    (current,) = await world.repository.artifacts(owner.id)
    assert current.id == artifact.id and current.target == artifact.target
    assert current.candidates[current.selected].provider_id == "alldebrid"
    assert current.candidates[current.selected].endpoints[0].address == GENERATED.format("switch.rar")
    assert current.execution is not None
    assert world.executor._addresses[current.execution.attempt_id] == GENERATED.format("switch.rar")
    assert (world.executor.jobs[current.execution.attempt_id].handle.correlation["destination"]
            == before["target"])
    assert len(await world.repository.requests(owner.id)) == 1
    assert world.client.unlocks.count(url) == 1


async def test_a_request_preparation_past_core_deadline_fails_truthfully_without_decomposing(tmp_path, monkeypatch):
    """Review R3-N5: the request's own preparation (a root switched to
    AllDebrid) is bounded by core's deadline: still generating 600 s later,
    its route attempt ends with core's typed failure and the request takes
    its ordinary failure -- never a member, never a second artifact."""
    from transfers import codec
    world, url, owner, artifact, _before = await _switched_to_alldebrid(tmp_path, monkeypatch,
                                                                        "l1-switch-deadline.sqlite3")
    await passes(world, count=2, step=1.0)
    assert len(await attempts("preparing")) == 1
    await passes(world, count=21)                                      # 651 s > the 600 s bound
    ended = [codec.error(row["error"]) for row in await attempts("failed") if row["error"]]
    assert any(error.category == Category.RESOLUTION_TEMPORARILY_FAILED and error.origin.value == "core"
               and error.retryability == Retryability.AFTER_RERESOLUTION for error in ended)
    assert [item.id for item in await world.repository.artifacts(owner.id)] == [artifact.id]
    assert len(await world.repository.requests(owner.id)) == 1         # never decomposed


async def test_an_immediate_refresh_is_unchanged(tmp_path, monkeypatch):
    """Outcome 7: a link regenerated at once is refreshed and resumed in the
    same turn as always -- no preparation, no provider wait."""
    world = await build(tmp_path, monkeypatch, "l1-immediate.sqlite3")
    url, owner, artifact = await running(world)
    expire(world, artifact, url, delayed=False)
    await passes(world, count=3, step=1.0)
    (current,) = await world.repository.artifacts(owner.id)
    assert current.id == artifact.id and current.execution is not None
    assert world.executor.jobs[current.execution.attempt_id].state == ExecutionState.RUNNING
    assert current.candidates[current.selected].endpoints[0].address.startswith("https://dl.example.org/2/")
    assert world.client.unlocks.count(url) == 2
    assert not world.client.polls(url)
    assert not await attempts("preparing")


async def test_only_a_continuation_provider_with_a_bound_makes_a_refresh_pending():
    """Outcome 7: every other provider's refresh keeps its meaning. A PREPARING
    refresh answer is a preparation only from a provider implementing
    ``CandidateRefreshContinuation`` and only with a positive, finite bound."""
    from dataclasses import replace as _replace
    from transfers.models import ProviderObservation, ProviderResource, ResolutionResult

    class RefreshOnly:
        async def refresh(self, candidate):
            raise AssertionError

    class Continuing(RefreshOnly):
        async def refresh_prepared(self, candidate, resource):
            raise AssertionError

    resource = ProviderResource("x", {"id": "1"})
    answer = ResolutionResult(ResourceState.PREPARING, observation=ProviderObservation(resource, ResourceState.PREPARING),
                              preparation_deadline_seconds=60.0)
    decide = TransferEngine._refresh_preparing_answer
    assert decide(Continuing(), answer)
    assert not decide(RefreshOnly(), answer)
    for bound in (None, 0, -1.0, float("inf"), float("nan"), True):
        assert not decide(Continuing(), _replace(answer, preparation_deadline_seconds=bound))
    assert not decide(Continuing(), _replace(answer, error=NormalizedError(
        Domain.PROVIDER, Category.RESOLUTION_FAILED, Stage.CANDIDATE_PREPARATION)))
