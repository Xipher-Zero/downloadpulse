"""DP 1.0.12 opportunistic resolution fairness.

The resolution scheduler (``TransferEngine.resolve_pending``) grants provider
resolution opportunities one fair unit at a time, re-reading current truth at
every admission boundary: a transfer that already owns a viable
executable/materialization path keeps enriching, but never stands an entire
sibling list ahead of an independent transfer that has no path at all.

A cycle boundary is never latency policy (reactive resolution closeout): a
request the cycle's own work created (a manifest child) and a request an
operator Retry / Resume / Resume All made runnable are admitted by the SAME
running cycle through the same bounded fair admission -- while a request the
cycle already admitted is never admitted twice merely because current truth
is re-read.

Every scenario is driven by an explicit fake provider whose ``resolve()`` calls
are individually gated with ``asyncio.Event`` -- no network, no production
monkeypatching, no sleep used as an assertion. ``_until`` only waits for a
durable fact that has no event of its own and fails the test on timeout.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest
import pytest_asyncio

import db.database as database
from fake_integrations import MemoryExecutor, ParcelProvider
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, Domain, NormalizedError, Origin, Retryability, Stage
from transfers.input_required import auth_required, username_password
from transfers.models import ResolutionResult, ResourceState, TransferRequest
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

GUARD_SECONDS = 10.0


class GatedProvider(ParcelProvider):
    """Parcel provider whose individual resolve() calls the test can hold open."""

    def __init__(self, identity: str = "parcel-lab", *, wire: dict | None = None):
        super().__init__(identity)
        # Shared by every provider of one runtime: provider-resolution I/O in
        # progress across all of them, and its peak.
        self.wire = wire if wire is not None else {"active": 0, "peak": 0}
        self.entered: list[str] = []
        self.finished: list[str] = []
        self.cancelled: list[str] = []
        self.active = 0
        self.max_active = 0
        self.gates: dict[str, asyncio.Event] = {}
        self.failing: set[str] = set()
        # Payloads whose failure is permanent: the request is durably
        # ``failed`` and only an operator Retry requeues it.
        self.terminal: set[str] = set()
        # Root payloads that resolve to an AVAILABLE resource whose manifest
        # fans out into child requests (``_members``) instead of a candidate.
        self.parcels: dict[str, tuple] = {}
        # Root payloads that first demand provider input. Their continuation
        # is gated and recorded like a resolve() call, under ``input:<payload>``;
        # a submitted password of ``rejected`` is challenged again.
        self.auth: set[str] = set()
        self._entry = asyncio.Condition()

    def hold(self, *payloads: str) -> None:
        for payload in payloads:
            self.gates[payload] = asyncio.Event()

    def open(self, *payloads: str) -> None:
        for payload in payloads or tuple(self.gates):
            self.gates[payload].set()

    async def wait_entered(self, *payloads: str) -> None:
        async with self._entry:
            await asyncio.wait_for(
                self._entry.wait_for(lambda: all(item in self.entered for item in payloads)),
                GUARD_SECONDS,
            )

    async def wait_entries(self, count: int) -> None:
        async with self._entry:
            await asyncio.wait_for(self._entry.wait_for(lambda: len(self.entered) >= count), GUARD_SECONDS)

    async def wait_active(self, count: int) -> None:
        async with self._entry:
            await asyncio.wait_for(self._entry.wait_for(lambda: self.active >= count), GUARD_SECONDS)

    async def resolve(self, request):
        if request.payload in self.auth:
            self.entered.append(request.payload)
            self.finished.append(request.payload)
            return ResolutionResult(ResourceState.UNKNOWN, input_required=auth_required(username_password()))
        return await self._call(request, request.payload)

    async def resolve_with_input(self, request, submitted):
        if submitted.value("password") == "rejected":
            self.entered.append(f"input:{request.payload}")
            self.finished.append(f"input:{request.payload}")
            return ResolutionResult(ResourceState.UNKNOWN, input_required=auth_required(username_password()))
        return await self._call(request, f"input:{request.payload}")

    async def _call(self, request, key: str):
        payload = request.payload
        self.entered.append(key)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.wire["active"] += 1
        self.wire["peak"] = max(self.wire["peak"], self.wire["active"])
        async with self._entry:
            self._entry.notify_all()
        try:
            gate = self.gates.get(key)
            if gate is not None:
                await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(key)
            raise
        finally:
            self.active -= 1
            self.wire["active"] -= 1
        self.finished.append(key)
        if payload in self.terminal:
            return ResolutionResult(ResourceState.UNKNOWN, error=NormalizedError(
                Domain.PROVIDER, Category.SOURCE_NOT_FOUND, Stage.RESOLUTION,
                retryability=Retryability.NEVER, origin=Origin.REMOTE_SOURCE,
                integration_id=self.descriptor.id,
            ))
        if payload in self.failing:
            return ResolutionResult(ResourceState.UNKNOWN, error=NormalizedError(
                Domain.NETWORK, Category.CONNECTION_FAILED, Stage.RESOLUTION,
                retryability=Retryability.BACKOFF, origin=Origin.REMOTE_SOURCE,
                integration_id=self.descriptor.id,
            ))
        if payload in self.parcels:
            return self.parcel(payload, state=ResourceState.AVAILABLE, files=self.parcels[payload])
        return ResolutionResult(
            ResourceState.AVAILABLE, (self.candidate(request.name or payload, payload=payload),),
        )


class GatedExecutor(MemoryExecutor):
    """Memory executor whose writer start the test can hold open: DownloadPulse
    Resume continues through a NEW writer, so the start of that writer is
    where Resume's artifact recovery is still in progress."""

    def __init__(self, authorize):
        super().__init__(authorize)
        self.resume_gate: asyncio.Event | None = None
        self.resuming = asyncio.Event()

    async def start(self, request, handle):
        if self.resume_gate is not None:
            self.resuming.set()
            await self.resume_gate.wait()
        return await super().start(request, handle)


def _members(payload: str, count: int) -> tuple:
    """Manifest of a parcel root: ``count`` files, one child request each."""
    return tuple((f"{payload}-m{index}.bin", f"{payload}/m{index}.bin", 4) for index in range(count))


def _member(payload: str, index: int) -> str:
    """Provider payload of the ``index``-th child of parcel root ``payload``."""
    return f"{payload}:{payload}/m{index}.bin"


class Runtime:
    def __init__(self, repository, provider, executor, engine, now, providers=()):
        self.repository = repository
        self.provider = provider
        self.providers = {item.descriptor.id: item for item in providers or (provider,)}
        self.executor = executor
        self.engine = engine
        self.now = now

    async def submit(self, prefix: str, count: int, *, priority=0):
        return await self.engine.submit(
            tuple(TransferRequest("parcel", f"{prefix}-{index}", name=f"{prefix}-{index}.bin")
                  for index in range(count)),
            name=prefix, priority=priority,
        )

    async def submit_routed(self, name: str, routed, *, priority=0):
        """One submission whose requests prefer the named provider each:
        ``routed`` is ``[(payload, provider_id), ...]``."""
        return await self.engine.submit(
            tuple(TransferRequest("parcel", payload, name=f"{payload}.bin", preferred_provider=provider_id)
                  for payload, provider_id in routed),
            name=name, priority=priority, deduplicate=False,
        )

    async def request_states(self, transfer_id: int) -> dict[str, str]:
        return {item.request.payload: item.state for item in await self.repository.requests(transfer_id)}

    async def settled(self, payloads) -> bool:
        """Every named provider call's outcome is durable: a materialized
        artifact, a root whose manifest fan-out is committed, or a request
        failure parked for a later retry."""
        artifacts, parked = set(), set()
        for transfer in await self.repository.active():
            artifacts |= await self.artifact_payloads(transfer.id)
            requests = await self.repository.requests(transfer.id)
            artifacts |= {item.request.payload for item in requests
                          if item.state == "resolved" and any(child.parent_id == item.id for child in requests)}
            parked |= {item.request.payload for item in requests
                       if item.state == "pending" and item.error is not None and item.retry_at > self.now[0]}
        return all(item.removeprefix("input:") in artifacts or item in parked for item in payloads)

    async def artifact_payloads(self, transfer_id: int) -> set[str]:
        requests = {item.id: item.request.payload for item in await self.repository.requests(transfer_id)}
        return {requests[item.request_id] for item in await self.repository.artifacts(transfer_id)}


async def _until(predicate) -> None:
    """Wait for a durable fact; a timeout is a test failure, never a pass."""
    async def poll():
        while not await predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(poll(), GUARD_SECONDS)


async def _build(tmp_path, monkeypatch, *, concurrency: int, providers=("parcel-lab",)) -> Runtime:
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "fairness.db")
    await database.init_db()
    repository = TransferRepository()
    registry = IntegrationRegistry()
    wire = {"active": 0, "peak": 0}
    gated = tuple(GatedProvider(identity, wire=wire) for identity in providers)
    provider = gated[0]
    executor = GatedExecutor(repository.authorize_execution)
    for item in gated:
        registry.register_provider(item)
    registry.register_executor(executor)
    now = [9000.0]
    engine = TransferEngine(
        repository, registry, download_root=str(tmp_path / "payloads"),
        policy=TransferPolicy(
            retry_delay=1, adoption_stability_seconds=0, max_active_executions=4,
            resolution_concurrency=concurrency, max_attempts=10,
        ),
        clock=lambda: now[0],
    )
    await engine.initialize()
    return Runtime(repository, provider, executor, engine, now, gated)


@pytest_asyncio.fixture
async def build(tmp_path, monkeypatch):
    cycles: list[asyncio.Task] = []
    runtimes: list[Runtime] = []

    async def factory(*, concurrency: int, providers=("parcel-lab",)) -> Runtime:
        runtime = await _build(tmp_path, monkeypatch, concurrency=concurrency, providers=providers)
        runtimes.append(runtime)
        return runtime

    factory.cycles = cycles
    yield factory
    for runtime in runtimes:
        for provider in runtime.providers.values():
            provider.open()
    for task in cycles:
        if not task.done():
            task.cancel()
    await asyncio.gather(*cycles, return_exceptions=True)


async def _drive(runtime: Runtime, cycle: asyncio.Task, expected: list[str], *, arrivals=None) -> None:
    """Open one gated provider call at a time and require the scheduler's
    decision order to be exactly ``expected``.

    Before a gate is opened every earlier call's post-resolution work is
    durable (an artifact, or a recorded request failure), so each admission
    boundary the scheduler sees is a function of settled truth only.

    ``arrivals[payload]`` is submitted while ``payload`` still owns the only
    provider slot -- i.e. strictly before the admission boundary that opening
    it creates -- and every such transfer's requests are held as well.
    """
    provider = runtime.provider
    for position, payload in enumerate(expected):
        await provider.wait_entries(position + 1)
        assert provider.entered == expected[:position + 1]
        await _until(lambda: runtime.settled(expected[:position]))
        for prefix, count in (arrivals or {}).get(payload, ()):
            provider.hold(*(f"{prefix}-{index}" for index in range(count)))
            await runtime.submit(prefix, count)
        provider.open(payload)
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == expected
    assert provider.max_active == 1


def _cycle(build, runtime: Runtime) -> asyncio.Task:
    task = asyncio.create_task(runtime.engine.resolve_pending())
    build.cycles.append(task)
    return task


async def _productive_transfer_with_blocked_enrichment(build, runtime: Runtime, *, requests: int, blocked: int):
    """Transfer A: its first request yields a viable path, ``blocked`` sibling
    requests then sit inside the provider, the rest are not yet admitted."""
    provider = runtime.provider
    transfer = await runtime.submit("a", requests)
    provider.hold(*(f"a-{index}" for index in range(1, requests)))
    cycle = _cycle(build, runtime)
    await provider.wait_entered(*(f"a-{index}" for index in range(1, blocked + 1)))

    async def first_path_exists():
        return "a-0" in await runtime.artifact_payloads(transfer.id)
    await _until(first_path_exists)
    return transfer, cycle


@pytest.mark.asyncio
async def test_later_transfer_resolves_while_earlier_cycle_is_still_blocked(build):
    """Section 13.1. A provider slot is idle and B is runnable, yet on BASE B
    cannot begin provider resolution until A's whole previously-admitted
    sibling set drains. Nothing of A is released before B must have started."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    a, cycle = await _productive_transfer_with_blocked_enrichment(build, runtime, requests=3, blocked=2)

    b = await runtime.submit("b", 1)
    # The production scheduler answers the submission wakeup with another
    # resolve_pending() call while the first cycle is still running.
    follow_up = _cycle(build, runtime)

    await provider.wait_entered("b-0")
    assert provider.finished.count("a-1") == provider.finished.count("a-2") == 0
    assert not cycle.done()

    async def b_has_path():
        return "b-0" in await runtime.artifact_payloads(b.id)
    await _until(b_has_path)
    assert provider.cancelled == []
    assert (await runtime.request_states(a.id))["a-1"] == "resolving"

    provider.open()
    await asyncio.wait_for(asyncio.gather(cycle, follow_up), GUARD_SECONDS)
    assert await runtime.artifact_payloads(a.id) == {"a-0", "a-1", "a-2"}


@pytest.mark.asyncio
async def test_new_transfer_gets_the_next_opportunity_without_preemption(build):
    """Section 13.2. Every slot is owned by A's in-flight enrichment; exactly
    one opportunity is released and B -- not A's next sibling -- receives it."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    a, cycle = await _productive_transfer_with_blocked_enrichment(build, runtime, requests=6, blocked=2)
    # Units admitted together may reach the provider in either order; WHICH
    # calls were admitted, and who receives the next opportunity, is exact.
    assert sorted(provider.entered) == ["a-0", "a-1", "a-2"]

    await runtime.submit("b", 1)
    provider.open("a-1")
    await provider.wait_entered("b-0")

    assert provider.entered[3:] == ["b-0"]
    assert provider.cancelled == []
    assert "a-2" not in provider.finished, "in-flight provider work must never be preempted"

    # B has nothing further to ask for, so the capacity returns to A's enrichment.
    await provider.wait_entered("a-3")
    assert provider.max_active <= 2

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert await runtime.artifact_payloads(a.id) == {f"a-{index}" for index in range(6)}


@pytest.mark.asyncio
async def test_single_transfer_uses_every_configured_resolution_slot(build):
    """Section 13.3. Fairness never serializes a lone transfer."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    a = await runtime.submit("a", 5)
    provider.hold(*(f"a-{index}" for index in range(5)))
    cycle = _cycle(build, runtime)

    await provider.wait_active(3)
    assert provider.active == 3
    assert len(provider.entered) == 3

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.max_active == 3
    assert await runtime.artifact_payloads(a.id) == {f"a-{index}" for index in range(5)}


@pytest.mark.asyncio
async def test_bootstrap_transfers_share_capacity_instead_of_draining_in_arrival_order(build):
    """Section 13.4. A's long sibling list does not occupy every slot while B
    and C -- equally pathless -- wait behind it."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    a = await runtime.submit("a", 6)
    b = await runtime.submit("b", 2)
    c = await runtime.submit("c", 2)
    provider.hold(*(f"{prefix}-{index}" for prefix, count in (("a", 6), ("b", 2), ("c", 2))
                    for index in range(count)))
    cycle = _cycle(build, runtime)

    await provider.wait_active(3)
    assert sorted(provider.entered) == ["a-0", "b-0", "c-0"]

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.max_active == 3
    for transfer, prefix, count in ((a, "a", 6), (b, "b", 2), (c, "c", 2)):
        assert await runtime.artifact_payloads(transfer.id) == {f"{prefix}-{index}" for index in range(count)}


@pytest.mark.asyncio
async def test_bootstrap_rotation_is_deterministic_round_robin(build):
    """Section 13.4. With one slot the provider-entry order is exactly the
    scheduler's decision order: pathless transfers rotate, none drains first."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    await runtime.submit("a", 3)
    await runtime.submit("b", 3)
    await runtime.submit("c", 3)
    everything = [f"{prefix}-{index}" for index in range(3) for prefix in "abc"]
    provider.failing = set(everything)
    provider.hold(*everything)

    await _drive(runtime, _cycle(build, runtime),
                 ["a-0", "b-0", "c-0", "a-1", "b-1", "c-1", "a-2", "b-2", "c-2"])


@pytest.mark.asyncio
async def test_pathless_transfer_outranks_enrichment_without_starving_it(build):
    """Sections 4.3, 4.7, 4.8. Three transfers already own a viable path and
    still have enrichment work; B has none and keeps failing. B receives the
    first opportunity of every round, and exactly one enrichment opportunity
    follows each round, so neither class starves the other."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    productive = [await runtime.submit(prefix, 3) for prefix in ("p", "q", "r")]
    provider.failing = {f"{prefix}-{index}" for prefix in "pqr" for index in (1, 2)}
    await runtime.engine.resolve_pending()
    for transfer, prefix in zip(productive, "pqr"):
        assert await runtime.artifact_payloads(transfer.id) == {f"{prefix}-0"}

    await runtime.submit("b", 3)
    provider.failing = {"b-0", "b-1", "b-2"}
    provider.hold(*(f"{prefix}-{index}" for prefix in "pqr" for index in (1, 2)), "b-0", "b-1", "b-2")
    provider.entered.clear()
    runtime.now[0] += 60

    await _drive(runtime, _cycle(build, runtime), [
        "b-0", "p-1", "b-1", "q-1", "b-2", "r-1",
        "p-2", "q-2", "r-2",
    ])
    for transfer, prefix in zip(productive, "pqr"):
        assert await runtime.artifact_payloads(transfer.id) == {f"{prefix}-{index}" for index in range(3)}


@pytest.mark.asyncio
async def test_classification_follows_current_truth_inside_one_cycle(build):
    """Section 4.7. A enters the cycle pathless and gains a writer path during
    it. From the next admission boundary its siblings are enrichment: B, still
    pathless, outranks them although A was served less recently. A cycle-wide
    classification snapshot would grant ``a-1`` where ``b-1`` is required."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    productive = await runtime.submit("p", 4)
    provider.failing = {"p-1", "p-2", "p-3"}
    await runtime.engine.resolve_pending()
    assert await runtime.artifact_payloads(productive.id) == {"p-0"}

    a = await runtime.submit("a", 4)
    await runtime.submit("b", 3)
    provider.failing = {"b-0", "b-1", "b-2"}
    provider.hold(*(f"{prefix}-{index}" for prefix, indexes in (("p", (1, 2, 3)), ("a", range(4)), ("b", range(3)))
                    for index in indexes))
    provider.entered.clear()
    runtime.now[0] += 60
    cycle = _cycle(build, runtime)

    await _drive(runtime, cycle,
                 ["a-0", "b-0", "p-1", "b-1", "a-1", "b-2", "p-2", "a-2", "p-3", "a-3"])
    assert await runtime.artifact_payloads(a.id) == {f"a-{index}" for index in range(4)}


@pytest.mark.asyncio
async def test_sustained_pathless_arrivals_never_starve_enrichment(build):
    """Section 4.8. A bootstrap round has bounded membership: the pathless
    transfers runnable when it starts. A is productive with ready enrichment;
    a new pathless transfer is submitted before EVERY admission boundary.

    Arrivals never extend the round in progress -- they join the next one --
    so A is granted exactly one enrichment opportunity after each round however
    long the arrivals continue, every arrival is still served before any
    further enrichment once its round starts, a member that stays pathless
    (``b1``) is served again in the following round, and A's remaining
    enrichment completes. Nothing in flight is preempted and the single slot
    is re-admitted at every boundary, round change or not.
    """
    runtime = await build(concurrency=1)
    provider = runtime.provider
    a = await runtime.submit("a", 4)
    provider.failing = {"a-1", "a-2", "a-3"}
    await runtime.engine.resolve_pending()
    assert await runtime.artifact_payloads(a.id) == {"a-0"}

    b1 = await runtime.submit("b1", 2)
    provider.failing = {"b1-0", "b1-1"}
    provider.hold("a-1", "a-2", "a-3", "b1-0", "b1-1")
    provider.entered.clear()
    runtime.now[0] += 60

    await _drive(runtime, _cycle(build, runtime), [
        "b1-0",                     # round 1 = {b1}
        "a-1",                      # round 1 served -> one enrichment turn (b2 already waiting)
        "b2-0", "b3-0", "b1-1",     # round 2 = {b1, b2, b3}; b4 and b5 arrive during it
        "a-2",                      # round 2 served -> one enrichment turn (b4, b5 already waiting)
        "b4-0", "b5-0",             # round 3 = {b4, b5}
        "a-3",                      # enrichment continues to completion
    ], arrivals={
        "b1-0": [("b2", 1)],
        "a-1": [("b3", 1)],
        "b2-0": [("b4", 1)],
        "b3-0": [("b5", 1)],
    })

    assert provider.cancelled == []
    assert await runtime.artifact_payloads(a.id) == {"a-0", "a-1", "a-2", "a-3"}
    assert await runtime.artifact_payloads(b1.id) == set()
    arrived = {item.name: item for item in await runtime.repository.active()}
    for prefix in ("b2", "b3", "b4", "b5"):
        assert await runtime.artifact_payloads(arrived[prefix].id) == {f"{prefix}-0"}


@pytest.mark.asyncio
async def test_round_changes_never_idle_a_resolution_slot(build):
    """Sections 4.6, 4.8. Two slots, a productive A and one pathless arrival
    before every boundary: exactly one call is opened at a time and the freed
    slot is re-admitted at once across every round change, while A keeps
    receiving its one enrichment turn per bootstrap round."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    a, cycle = await _productive_transfer_with_blocked_enrichment(build, runtime, requests=5, blocked=2)
    assert sorted(provider.entered) == ["a-0", "a-1", "a-2"]

    steps = [            # (arrival submitted first, call then opened, call admitted into the freed slot)
        ("b1", "a-1", "b1-0"),   # no round populated: the new pathless transfer is next
        ("b2", "a-2", "a-3"),    # round {b1} served -> enrichment turn; b2 joins the next round
        ("b3", "b1-0", "b2-0"),  # round {b2, b3}
        ("b4", "a-3", "b3-0"),   # ... b4 arrived too late for it
        ("b5", "b2-0", "a-4"),   # round served -> enrichment turn
        (None, "b3-0", "b4-0"),  # round {b4, b5}
        (None, "a-4", "b5-0"),
    ]
    for position, (arrival, opened, admitted) in enumerate(steps):
        if arrival:
            provider.hold(f"{arrival}-0")
            await runtime.submit(arrival, 1)
        provider.open(opened)
        await provider.wait_entries(4 + position)
        assert provider.entered[-1] == admitted
        assert provider.entered[3:] == [step[2] for step in steps[:position + 1]]
        await provider.wait_active(2)
        assert provider.active == 2

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.cancelled == [] and provider.max_active == 2
    assert await runtime.artifact_payloads(a.id) == {f"a-{index}" for index in range(5)}
    for transfer in await runtime.repository.active():
        if transfer.id != a.id:
            assert await runtime.artifact_payloads(transfer.id) == {f"{transfer.name}-0"}


@pytest.mark.asyncio
async def test_explicit_priority_outranks_scheduling_class(build):
    """Section 4.3. A user-assigned higher priority is preserved: productive
    high-priority enrichment still precedes a pathless lower-priority transfer."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    high = await runtime.submit("h", 3, priority=5)
    provider.failing = {"h-1", "h-2"}
    await runtime.engine.resolve_pending()
    assert await runtime.artifact_payloads(high.id) == {"h-0"}

    await runtime.submit("b", 2)
    provider.failing = set()
    provider.hold("h-1", "h-2", "b-0", "b-1")
    provider.entered.clear()
    runtime.now[0] += 60

    await _drive(runtime, _cycle(build, runtime), ["h-1", "h-2", "b-0", "b-1"])


@pytest.mark.asyncio
async def test_enrichment_is_never_abandoned(build):
    """Section 13.5. Every sibling request still resolves after its transfer
    already owns a writer path, across all competing transfers."""
    runtime = await build(concurrency=2)
    transfers = {prefix: await runtime.submit(prefix, 4) for prefix in ("a", "b", "c")}

    await runtime.engine.resolve_pending()

    for prefix, transfer in transfers.items():
        assert await runtime.artifact_payloads(transfer.id) == {f"{prefix}-{index}" for index in range(4)}
        assert set((await runtime.request_states(transfer.id)).values()) == {"resolved"}
    assert sorted(runtime.provider.entered) == sorted(
        f"{prefix}-{index}" for prefix in "abc" for index in range(4))
    assert runtime.provider.max_active <= 2


@pytest.mark.asyncio
async def test_large_multilink_has_bounded_admitted_work(build):
    """Section 13.6. A 100-request transfer holds ``resolution_concurrency``
    admitted units, not one parked coroutine per request."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    a = await runtime.submit("a", 100)
    provider.hold(*(f"a-{index}" for index in range(100)))
    baseline = len(asyncio.all_tasks())
    cycle = _cycle(build, runtime)

    await provider.wait_active(3)
    states = await runtime.request_states(a.id)
    assert sum(state == "resolving" for state in states.values()) == 3
    assert sum(state == "pending" for state in states.values()) == 97
    # The cycle itself plus one admitted unit per configured slot.
    assert len(asyncio.all_tasks()) - baseline <= 1 + 3

    b = await runtime.submit("b", 1)
    provider.open("a-0")
    await provider.wait_entered("b-0")
    assert len(provider.entered) == 4
    assert len(asyncio.all_tasks()) - baseline <= 1 + 3 + 1

    provider.open()
    await asyncio.wait_for(cycle, 60)
    assert provider.max_active == 3
    assert len(await runtime.artifact_payloads(a.id)) == 100
    assert await runtime.artifact_payloads(b.id) == {"b-0"}


@pytest.mark.asyncio
async def test_paused_and_cancelled_work_is_never_admitted(build):
    """Section 14.6. Fair admission re-checks liveness before provider side
    effects; it never resurrects paused or cancelled transfers."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    paused = await runtime.submit("p", 2)
    cancelled = await runtime.submit("x", 2)
    await runtime.submit("l", 2)
    await runtime.engine.pause(paused.id)
    await runtime.engine.cancel(cancelled.id)

    await runtime.engine.resolve_pending()

    assert provider.entered == ["l-0", "l-1"]


# ---------------------------------------------------------------------------
# Reactive resolution: work that becomes runnable DURING a running cycle.
# ---------------------------------------------------------------------------


async def _fan_out_is_durable(runtime: Runtime, transfer_id: int, root: str) -> None:
    """The root's manifest fan-out is committed: its children are durable."""
    async def committed():
        records = await runtime.repository.requests(transfer_id)
        return any(item.request.payload == root and item.state == "resolved" for item in records) and any(
            item.parent_id for item in records)
    await _until(committed)


@pytest.mark.asyncio
async def test_manifest_child_is_admitted_by_the_cycle_that_created_it(build):
    """A root resolves inside a running cycle and its manifest fan-out makes a
    child durably runnable while ``x-0`` keeps that one cycle alive with a
    provider slot idle. On BASE the child is "the next cycle's work" and never
    reaches the provider before this cycle returns; the root is never
    re-admitted by re-reading current truth."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    provider.parcels["a-0"] = _members("a-0", 1)
    child = _member("a-0", 0)
    provider.hold("x-0", child)
    await runtime.submit("x", 1)
    a = await runtime.submit("a", 1)
    cycle = _cycle(build, runtime)

    await provider.wait_entered("x-0")
    await _fan_out_is_durable(runtime, a.id, "a-0")
    await provider.wait_entered(child)
    assert not cycle.done(), "the child was admitted by the cycle that created it"
    assert "x-0" not in provider.finished and provider.cancelled == []
    assert provider.entered.count("a-0") == 1

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered.count("a-0") == 1 and provider.entered.count(child) == 1
    assert await runtime.artifact_payloads(a.id) == {child}
    assert set((await runtime.request_states(a.id)).values()) == {"resolved"}


@pytest.mark.asyncio
async def test_manifest_children_join_bounded_admission(build):
    """A root that fans out into 40 children parks nothing: the children are
    admitted through the same bounded machinery -- ``resolution_concurrency``
    units in the provider, never one coroutine per child -- and a new
    independent transfer still receives the next opportunity."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    provider.parcels["a-0"] = _members("a-0", 40)
    children = [_member("a-0", index) for index in range(40)]
    provider.hold(*children)
    a = await runtime.submit("a", 1)
    baseline = len(asyncio.all_tasks())
    cycle = _cycle(build, runtime)

    await provider.wait_active(3)
    assert provider.active == 3 and len(provider.entered) == 1 + 3
    states = await runtime.request_states(a.id)
    assert sum(states[child] == "resolving" for child in children) == 3
    assert sum(states[child] == "pending" for child in children) == 37
    # The cycle itself plus one admitted unit per configured slot.
    assert len(asyncio.all_tasks()) - baseline <= 1 + 3

    b = await runtime.submit("b", 1)
    provider.open(provider.entered[1])
    await provider.wait_entered("b-0")
    assert len(provider.entered) == 1 + 3 + 1
    assert len(asyncio.all_tasks()) - baseline <= 1 + 3 + 1

    provider.open()
    await asyncio.wait_for(cycle, 60)
    assert provider.max_active == 3 and provider.cancelled == []
    assert sorted(provider.entered) == sorted(["a-0", "b-0", *children])
    assert await runtime.artifact_payloads(a.id) == set(children)
    assert await runtime.artifact_payloads(b.id) == {"b-0"}


@pytest.mark.asyncio
async def test_manifest_children_take_no_fast_lane(build):
    """Children are ordinary work of their transfer. A's root used A's turn of
    the bootstrap round, so its first child waits for pathless B and for the
    one enrichment turn owed to productive P; once that child gives A a path
    the second child is enrichment and again follows pathless B and P."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    productive = await runtime.submit("p", 3)
    provider.failing = {"p-1", "p-2"}
    await runtime.engine.resolve_pending()
    assert await runtime.artifact_payloads(productive.id) == {"p-0"}

    provider.parcels["a-0"] = _members("a-0", 2)
    first, second = _member("a-0", 0), _member("a-0", 1)
    a = await runtime.submit("a", 1)
    await runtime.submit("b", 2)
    provider.failing = {"b-0", "b-1"}
    provider.hold("p-1", "p-2", "a-0", first, second, "b-0", "b-1")
    provider.entered.clear()
    runtime.now[0] += 60

    await _drive(runtime, _cycle(build, runtime), ["a-0", "b-0", "p-1", first, "b-1", "p-2", second])
    assert await runtime.artifact_payloads(a.id) == {first, second}
    assert await runtime.artifact_payloads(productive.id) == {"p-0", "p-1", "p-2"}


@pytest.mark.parametrize("command", ["delete", "cancel"])
@pytest.mark.asyncio
async def test_child_of_a_transfer_retired_before_its_admission_never_executes(build, command):
    """Section 23. A's children become durable while B owns the only slot; A
    is then deleted/cancelled. Same-cycle discovery never resurrects them."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    provider.parcels["a-0"] = _members("a-0", 3)
    provider.hold("a-0", "b-0", *(_member("a-0", index) for index in range(3)))
    a = await runtime.submit("a", 1)
    b = await runtime.submit("b", 1)
    cycle = _cycle(build, runtime)

    await provider.wait_entered("a-0")
    provider.open("a-0")
    await provider.wait_entered("b-0")
    await _fan_out_is_durable(runtime, a.id, "a-0")
    if command == "delete":
        await runtime.engine.delete(a.id, remote=False)
    else:
        await runtime.engine.cancel(a.id)

    provider.open("b-0")
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0"]
    assert provider.cancelled == []
    assert await runtime.artifact_payloads(b.id) == {"b-0"}


@pytest.mark.asyncio
async def test_paused_child_is_not_admitted_until_resume_wakes_the_same_cycle(build):
    """Section 23 + 8.1. A is paused after its child became durable: the child
    makes no provider contact while paused, and Resume hands it to the SAME
    running cycle -- exactly once."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    provider.parcels["a-0"] = _members("a-0", 1)
    child = _member("a-0", 0)
    provider.hold("a-0", child, "b-0", "b-1")
    a = await runtime.submit("a", 1)
    await runtime.submit("b", 2)
    cycle = _cycle(build, runtime)

    await provider.wait_entered("a-0")
    provider.open("a-0")
    await provider.wait_entered("b-0")
    await _fan_out_is_durable(runtime, a.id, "a-0")
    await runtime.engine.pause(a.id)
    provider.open("b-0")
    await provider.wait_entered("b-1")
    assert child not in provider.entered

    assert await runtime.engine.resume(a.id) == ()
    provider.open("b-1")
    await provider.wait_entered(child)
    assert not cycle.done()

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0", "b-1", child]
    assert await runtime.artifact_payloads(a.id) == {child}


async def _terminally_failed(runtime: Runtime, prefix: str, count: int, *, terminal, failing=()):
    """A transfer whose named requests failed in an EARLIER cycle: ``terminal``
    ones are durably ``failed`` (only an operator Retry requeues them)."""
    provider = runtime.provider
    transfer = await runtime.submit(prefix, count)
    provider.terminal, provider.failing = set(terminal), set(failing)
    await runtime.engine.resolve_pending()
    states = await runtime.request_states(transfer.id)
    assert all(states[payload] == "failed" for payload in terminal)
    provider.terminal = set()
    provider.entered.clear()
    runtime.now[0] += 60
    return transfer


@pytest.mark.asyncio
async def test_operator_retry_wakes_the_running_cycle(build):
    """Section 7. B's request failed permanently before this cycle, so the
    cycle passed B over. Operator Retry durably requeues it while A still owns
    the cycle and a slot is idle; on BASE the requeued request waits for the
    cycle to end."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    b = await _terminally_failed(runtime, "b", 1, terminal={"b-0"})
    provider.hold("a-0", "b-0")
    await runtime.submit("a", 1)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0")
    assert provider.entered == ["a-0"]

    assert await runtime.engine.retry(b.id) is True
    assert (await runtime.request_states(b.id))["b-0"] in {"pending", "resolving"}
    await provider.wait_entered("b-0")
    assert not cycle.done(), "Retry was served by the running cycle"
    assert "a-0" not in provider.finished and provider.cancelled == []

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0"]
    assert await runtime.artifact_payloads(b.id) == {"b-0"}


@pytest.mark.asyncio
async def test_retry_racing_in_flight_work_requeues_without_duplicating_it(build):
    """Section 7.3. ``b-1`` is inside the provider when Retry arrives. Retry
    serializes behind that in-flight unit, only the permanently failed ``b-0``
    is a new incarnation, and ``b-1`` is never admitted a second time."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    b = await _terminally_failed(runtime, "b", 2, terminal={"b-0"}, failing={"b-1"})
    provider.hold("a-0", "b-0", "b-1")
    await runtime.submit("a", 1)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0", "b-1")

    retry = asyncio.create_task(runtime.engine.retry(b.id))
    build.cycles.append(retry)
    await asyncio.sleep(0)
    assert not retry.done()
    assert (await runtime.request_states(b.id)) == {"b-0": "failed", "b-1": "resolving"}

    provider.open("b-1")
    assert await asyncio.wait_for(retry, GUARD_SECONDS) is True
    await provider.wait_entered("b-0")
    assert not cycle.done() and "a-0" not in provider.finished

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert sorted(provider.entered) == ["a-0", "b-0", "b-1"]
    assert provider.cancelled == []
    assert await runtime.artifact_payloads(b.id) == {"b-0"}


@pytest.mark.asyncio
async def test_reconsidering_a_transfer_never_readmits_its_in_flight_requests(build):
    """Sections 5.3, 9.C. Resume names B while both of its requests are inside
    the provider and durably ``resolving`` -- a state that looks schedulable
    when current truth is re-read. With a slot idle neither is admitted again;
    ``c-0``, submitted afterwards, proves the scheduler did reassess."""
    runtime = await build(concurrency=4)
    provider = runtime.provider
    provider.hold("a-0", "b-0", "b-1")
    await runtime.submit("a", 1)
    b = await runtime.submit("b", 2)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0", "b-0", "b-1")

    await runtime.engine.pause(b.id)
    assert await runtime.engine.resume(b.id) == ()
    await runtime.submit("c", 1)
    await provider.wait_entered("c-0")
    assert sorted(provider.entered) == ["a-0", "b-0", "b-1", "c-0"]
    assert await runtime.request_states(b.id) == {"b-0": "resolving", "b-1": "resolving"}

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert sorted(provider.entered) == ["a-0", "b-0", "b-1", "c-0"]
    assert await runtime.artifact_payloads(b.id) == {"b-0", "b-1"}


@pytest.mark.asyncio
async def test_resume_wakes_the_running_cycle_and_leaves_paused_siblings_paused(build):
    """Sections 8.1, 18.3. B and S are paused before the cycle, which passes
    both over. Resume(B) makes B admissible while A still owns the cycle; on
    BASE B waits for the cycle to end. S stays paused and untouched."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    provider.hold("a-0", "b-0")
    await runtime.submit("a", 1)
    b = await runtime.submit("b", 1)
    s = await runtime.submit("s", 1)
    await runtime.engine.pause(b.id)
    await runtime.engine.pause(s.id)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0")

    assert await runtime.engine.resume(b.id) == ()
    await provider.wait_entered("b-0")
    assert not cycle.done(), "Resume was served by the running cycle"
    assert "a-0" not in provider.finished and provider.cancelled == []
    assert (await runtime.repository.get(s.id)).paused

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0"]
    assert await runtime.artifact_payloads(b.id) == {"b-0"}
    assert (await runtime.repository.get(s.id)).paused


@pytest.mark.asyncio
async def test_resume_one_under_global_pause_admits_only_that_transfer(build):
    """Section 8.3. Resume of one transfer while globally paused keeps the
    existing contract -- every sibling becomes individually paused, the global
    pause ends -- and only the resumed transfer reaches the provider."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    provider.hold("a-0", "b-0")
    a = await runtime.submit("a", 1)
    b = await runtime.submit("b", 1)
    s = await runtime.submit("s", 1)
    await runtime.engine.pause(b.id)
    await runtime.engine.pause(s.id)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0")
    await runtime.engine.pause_all()
    assert provider.entered == ["a-0"]

    assert await runtime.engine.resume(b.id) == ()
    await provider.wait_entered("b-0")
    assert not cycle.done()
    assert not await runtime.repository.globally_paused()
    assert (await runtime.repository.get(a.id)).paused and (await runtime.repository.get(s.id)).paused

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0"]


@pytest.mark.asyncio
async def test_resume_reaches_the_scheduler_before_artifact_recovery_returns(build):
    """Section 21.3 boundary. ``resume()`` holds no transfer lock, and its
    durable unpause is complete before it starts artifact recovery, so that is
    where the scheduler is told: B's parked request reaches the provider while
    ``resume()`` is still blocked inside the start of B's resumed writer."""
    runtime = await build(concurrency=2)
    provider, executor = runtime.provider, runtime.executor
    b = await runtime.submit("b", 2)
    provider.failing = {"b-1"}
    await runtime.engine.resolve_pending()
    await runtime.engine.reconcile_executions()
    assert await runtime.artifact_payloads(b.id) == {"b-0"}
    assert [call[0] for call in executor.calls].count("start") == 1
    await runtime.engine.pause(b.id)

    provider.failing = set()
    provider.entered.clear()
    runtime.now[0] += 60
    provider.hold("a-0", "b-1")
    await runtime.submit("a", 1)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0")

    executor.resume_gate = asyncio.Event()
    resume = asyncio.create_task(runtime.engine.resume(b.id))
    build.cycles.append(resume)
    await asyncio.wait_for(executor.resuming.wait(), GUARD_SECONDS)
    await provider.wait_entered("b-1")
    assert not resume.done() and not cycle.done()

    executor.resume_gate.set()
    assert await asyncio.wait_for(resume, GUARD_SECONDS) == ()
    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-1"]
    assert await runtime.artifact_payloads(b.id) == {"b-0", "b-1"}


@pytest.mark.asyncio
async def test_resume_all_wakes_the_running_cycle_for_every_resumed_transfer(build):
    """Sections 8.2, 18.2. B and C are paused before the cycle. Resume All
    makes both admissible; the running cycle admits them through ordinary fair
    bounded admission -- one free slot, one unit -- with no cycle restart."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    provider.hold("a-0", "b-0", "c-0")
    a = await runtime.submit("a", 1)
    b = await runtime.submit("b", 1)
    c = await runtime.submit("c", 1)
    await runtime.engine.pause(b.id)
    await runtime.engine.pause(c.id)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("a-0")

    results = await runtime.engine.resume_all()
    assert results == {a.id: (), b.id: (), c.id: ()}
    assert not (await runtime.repository.get(b.id)).paused and not (await runtime.repository.get(c.id)).paused
    await provider.wait_entered("b-0")
    assert provider.entered == ["a-0", "b-0"]

    provider.open("b-0")
    await provider.wait_entered("c-0")
    assert not cycle.done(), "Resume All was served by the running cycle"
    assert "a-0" not in provider.finished and provider.cancelled == []

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert provider.entered == ["a-0", "b-0", "c-0"]
    assert await runtime.artifact_payloads(b.id) == {"b-0"}
    assert await runtime.artifact_payloads(c.id) == {"c-0"}


def test_operator_triggers_signal_the_one_scheduler_wake_and_nothing_else():
    """Sections 2.3, 21. Retry / Resume / Resume All only tell the existing
    scheduler owner that work may be runnable: one wake call each (Resume All
    once per batch, outside its per-transfer loop), and no scheduling policy."""
    for command in (TransferEngine.retry, TransferEngine.resume, TransferEngine.resume_all):
        source = inspect.getsource(command)
        assert source.count("self._resolution_opportunity(") == 1, command.__name__
        for policy in ("_ResolutionCycle", "_resolution_cycle", "_admit_resolution_unit", "_resolution_work",
                       "_fair_resolution_choice", "create_task", "asyncio.Event"):
            assert policy not in source, (command.__name__, policy)
    batch = inspect.getsource(TransferEngine.resume_all)
    wake = next(line for line in batch.splitlines() if "self._resolution_opportunity(" in line)
    loop = next(line for line in batch.splitlines() if line.lstrip().startswith("for transfer in"))
    assert len(wake) - len(wake.lstrip()) <= len(loop) - len(loop.lstrip())


async def _challenged(runtime: Runtime, prefix: str, *, password: str = "accepted", members: int = 1):
    """Transfer whose root ``<prefix>-0`` demanded provider input in an EARLIER
    cycle; the operator's submission is waiting for the next continuation,
    which -- when accepted -- fans out into ``members`` child requests."""
    provider = runtime.provider
    root = f"{prefix}-0"
    provider.auth.add(root)
    provider.parcels[root] = _members(root, members)
    transfer = await runtime.submit(prefix, 1)
    await runtime.engine.resolve_pending()
    challenge = await runtime.engine.challenges.current(transfer.id)
    assert challenge is not None and provider.entered == [root]
    await runtime.engine.submit_input(transfer.id, challenge.id, "username_password",
                                      {"username": "operator", "password": password})
    provider.entered.clear()
    return transfer, challenge


@pytest.mark.asyncio
async def test_provider_input_continuation_children_are_admitted_by_the_same_cycle(build):
    """A provider-input continuation is admitted by a running cycle, satisfies
    the challenge and fans out a durable child while ``x-0`` keeps that cycle
    alive with a slot idle. The continuation is applied exactly once, the root
    is never resolved again, and the child is this cycle's work."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    a, challenge = await _challenged(runtime, "a")
    child = _member("a-0", 0)
    provider.hold("x-0", child)
    await runtime.submit("x", 1)
    cycle = _cycle(build, runtime)

    await provider.wait_entered("x-0", "input:a-0")
    await _fan_out_is_durable(runtime, a.id, "a-0")
    assert await runtime.engine.challenges.current(a.id) is None
    await provider.wait_entered(child)
    assert not cycle.done(), "the continuation's child was admitted by the same cycle"
    assert "x-0" not in provider.finished and provider.cancelled == []

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert sorted(provider.entered) == sorted(["x-0", "input:a-0", child])
    assert await runtime.artifact_payloads(a.id) == {child}
    assert await runtime.engine.challenges.current(a.id) is None


@pytest.mark.asyncio
async def test_provider_input_challenge_that_persists_still_blocks_the_transfer(build):
    """The continuation is rejected and the provider challenges again. Current
    challenge truth stays authoritative: A's other request is pending and
    ready, yet it makes no provider contact, and neither the old nor the
    replacement challenge is continued a second time."""
    runtime = await build(concurrency=2)
    provider = runtime.provider
    provider.auth.add("a-0")
    a = await runtime.submit("a", 2)
    provider.failing = {"a-1"}
    await runtime.engine.resolve_pending()
    first = await runtime.engine.challenges.current(a.id)
    assert first is not None and sorted(provider.entered) == ["a-0", "a-1"]
    await runtime.engine.submit_input(a.id, first.id, "username_password",
                                      {"username": "operator", "password": "rejected"})
    provider.failing = set()
    provider.entered.clear()
    runtime.now[0] += 60
    assert (await runtime.request_states(a.id))["a-1"] == "pending"

    provider.hold("x-0")
    await runtime.submit("x", 1)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("x-0", "input:a-0")

    async def replaced():
        current = await runtime.engine.challenges.current(a.id)
        return current is not None and current.id != first.id
    await _until(replaced)
    # ``y-0`` is submitted afterwards: once it has been admitted the scheduler
    # has reassessed A under the replacement challenge as well.
    await runtime.submit("y", 1)
    await provider.wait_entered("y-0")
    assert not cycle.done()
    assert sorted(provider.entered) == ["input:a-0", "x-0", "y-0"]

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert sorted(provider.entered) == ["input:a-0", "x-0", "y-0"]
    assert (await runtime.request_states(a.id))["a-1"] == "pending"
    assert await runtime.artifact_payloads(a.id) == set()


@pytest.mark.asyncio
async def test_provider_input_children_take_no_fast_lane(build):
    """A child a continuation created is ordinary work of its transfer: the
    continuation used A's turn of the bootstrap round, so the child waits for
    pathless B and for the one enrichment turn owed to productive P."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    productive = await runtime.submit("p", 3)
    provider.failing = {"p-1", "p-2"}
    await runtime.engine.resolve_pending()
    assert await runtime.artifact_payloads(productive.id) == {"p-0"}
    provider.entered.clear()

    a, _challenge = await _challenged(runtime, "a", members=2)
    first, second = _member("a-0", 0), _member("a-0", 1)
    await runtime.submit("b", 2)
    provider.failing = {"b-0", "b-1"}
    provider.hold("p-1", "p-2", "input:a-0", first, second, "b-0", "b-1")
    runtime.now[0] += 60

    await _drive(runtime, _cycle(build, runtime), ["input:a-0", "b-0", "p-1", first, "b-1", "p-2", second])
    assert await runtime.artifact_payloads(a.id) == {first, second}


@pytest.mark.asyncio
async def test_provider_input_children_join_bounded_admission(build):
    """A continuation that fans out into 30 children parks nothing: they join
    the same bounded admission, never one coroutine per child."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    a, _challenge = await _challenged(runtime, "a", members=30)
    children = [_member("a-0", index) for index in range(30)]
    provider.hold(*children)
    baseline = len(asyncio.all_tasks())
    cycle = _cycle(build, runtime)

    await provider.wait_active(3)
    assert provider.active == 3 and len(provider.entered) == 1 + 3
    states = await runtime.request_states(a.id)
    assert sum(states[child] == "resolving" for child in children) == 3
    assert sum(states[child] == "pending" for child in children) == 27
    assert len(asyncio.all_tasks()) - baseline <= 1 + 3

    provider.open()
    await asyncio.wait_for(cycle, 60)
    assert provider.max_active == 3 and provider.cancelled == []
    assert sorted(provider.entered) == sorted(["input:a-0", *children])
    assert await runtime.artifact_payloads(a.id) == set(children)


# ---------------------------------------------------------------------------
# Bounded resolution fairness and incremental candidate readiness (1.0.13).
#
# Provider fairness is a choice AT an admission boundary among one transfer's
# ready provider-I/O requests: it never preempts a call in progress and never
# frees a slot a slow provider holds. Waits below are therefore measured in
# legal slot releases, never in wall-clock time.
# ---------------------------------------------------------------------------

SLOW, FAST = "prov-slow", "prov-fast"


async def _backoff_then_runnable(runtime: Runtime, transfer_id: int, payloads) -> None:
    """``payloads`` failed retryably earlier; their persisted backoff passes
    now and the running cycle is told so (the one scheduler wake).

    Parked means the durable backoff AND the end of each failed unit: its own
    closing census (``_resolution_census(served=...)``) has kept the request as
    this cycle's work at that deadline, so it is no longer ``admitted``. The
    backoff is written before that census runs; a clock moved past the
    deadline in between would have the census record the request as served,
    and the wake would never offer it again -- an order a real clock cannot
    produce (the census runs at once, against a real backoff)."""
    async def parked():
        cycle = runtime.engine._resolution_cycle
        states = {item.request.payload: item for item in await runtime.repository.requests(transfer_id)}
        return cycle is not None and all(
            states[payload].state == "pending" and states[payload].retry_at > runtime.now[0]
            and states[payload].id not in cycle.admitted
            for payload in payloads)
    await _until(parked)
    runtime.now[0] += 1000
    runtime.engine._resolution_opportunity(transfer_id)


@pytest.mark.asyncio
async def test_a_slow_provider_never_takes_the_next_released_slot_from_a_runnable_fast_one(build):
    """Scenario 1. Six requests of one transfer resolve through the slow
    provider and hold every slot; two requests whose links name the SAME
    host (rapidgator) resolve through another provider and become runnable
    only after every slot is taken. Grouping is by the resolving provider,
    never the host. Fairness cannot free an occupied slot: the fast group
    waits for one legal release -- and then receives it, ahead of the slow
    group's next request, which the census lists first. Observed worst case:
    1 legal slot release, 0 further slow admissions before it."""
    runtime = await build(concurrency=3, providers=(SLOW, FAST))
    slow, fast = runtime.providers[SLOW], runtime.providers[FAST]
    slow_payloads = [f"rapidgator-{index}" for index in range(6)]
    fast_payloads = ["rapidgator-b0", "rapidgator-b1"]
    slow.hold(*slow_payloads)
    fast.failing.update(fast_payloads)                                  # runnable only after a backoff
    transfer = await runtime.submit_routed("mixed", [*((p, SLOW) for p in slow_payloads),
                                                     *((p, FAST) for p in fast_payloads)])
    cycle = _cycle(build, runtime)

    await slow.wait_active(3)
    assert sorted(slow.entered) == slow_payloads[:3]
    fast.failing.clear()
    await _backoff_then_runnable(runtime, transfer.id, fast_payloads)
    assert slow.active == 3 and fast.entered.count("rapidgator-b0") == 1, "no slot was freed for it"

    slow.open("rapidgator-0")                                           # ONE legal release
    await fast.wait_entries(len(fast_payloads) + 1)
    assert fast.entered[-1] == "rapidgator-b0"
    assert "rapidgator-3" not in slow.entered, "the slow group's next request did not take the released slot"
    await fast.wait_entries(len(fast_payloads) * 2)
    await slow.wait_entered("rapidgator-3")                             # then capacity returns to the slow group

    slow.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert runtime.provider.wire["peak"] == 3                           # one global ceiling, across providers
    assert await runtime.artifact_payloads(transfer.id) == {*slow_payloads, *fast_payloads}


@pytest.mark.asyncio
async def test_fairness_is_work_conserving_when_only_one_provider_has_runnable_work(build):
    """Scenario 2. The other provider's requests are parked in backoff: the
    slow provider uses every permitted slot and receives every released one
    at once -- no slot is idled or reserved for a group that cannot run."""
    runtime = await build(concurrency=3, providers=(SLOW, FAST))
    slow, fast = runtime.providers[SLOW], runtime.providers[FAST]
    slow_payloads = [f"one-{index}" for index in range(5)]
    slow.hold(*slow_payloads)
    fast.failing.add("two-0")
    transfer = await runtime.submit_routed("conserving", [*((p, SLOW) for p in slow_payloads), ("two-0", FAST)])
    cycle = _cycle(build, runtime)

    await slow.wait_active(3)
    async def parked():
        return (await runtime.request_states(transfer.id))["two-0"] == "pending"
    await _until(parked)
    slow.open("one-0")
    await slow.wait_entered("one-3")
    assert slow.active == 3

    fast.failing.clear()
    slow.open()
    runtime.now[0] += 1000
    runtime.engine._resolution_opportunity(transfer.id)
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert runtime.provider.wire["peak"] == 3
    assert await runtime.artifact_payloads(transfer.id) == {*slow_payloads, "two-0"}


@pytest.mark.asyncio
async def test_provider_fairness_never_inverts_transfer_priority(build):
    """Scenario 3. Provider fairness only chooses among the requests of the
    transfer the scheduler already selected. A higher-priority transfer whose
    provider is the busy one still receives the released slot before a lower
    priority transfer of an idle provider."""
    runtime = await build(concurrency=2, providers=(SLOW, FAST))
    slow, fast = runtime.providers[SLOW], runtime.providers[FAST]
    slow.hold("hi-0", "hi-1", "hi-2")
    fast.hold("lo-0")
    high = await runtime.submit_routed("high", [("hi-0", SLOW), ("hi-1", SLOW), ("hi-2", SLOW)], priority=5)
    await runtime.submit_routed("low", [("lo-0", FAST)])
    cycle = _cycle(build, runtime)

    await slow.wait_active(2)
    assert fast.entered == []
    slow.open("hi-0")
    await slow.wait_entered("hi-2")
    assert fast.entered == [], "the lower-priority transfer waits whatever its provider"

    slow.open()
    fast.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert await runtime.artifact_payloads(high.id) == {"hi-0", "hi-1", "hi-2"}


@pytest.mark.asyncio
async def test_a_held_cohort_decision_never_stops_provider_resolution_and_parks_bounded_work(build):
    """Scenario 4 (Contract B). Every equivalence/canonical decision of the
    transfer waits on its cohort lock, held here. Provider resolution of the
    transfer's other links still proceeds through the free slots: each
    resolution unit ends at its durable result (``materializing``), and the
    decisions wait as qualification work bounded by one concurrency width --
    not one parked coroutine per resolved link. On BASE every resolved unit
    kept waiting for the lock inside its admission, and provider work stopped
    after 2 x concurrency links. Observed wait for provider admission behind
    qualification: 0 boundaries."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    transfer = await runtime.submit("held", 12)
    lock = runtime.engine._cohort_locks.setdefault(transfer.id, asyncio.Lock())
    await lock.acquire()
    baseline = len(asyncio.all_tasks())
    cycle = _cycle(build, runtime)
    try:
        await provider.wait_entries(12)
        async def all_durable():
            return set((await runtime.request_states(transfer.id)).values()) == {"materializing"}
        await _until(all_durable)
        cycle_ = runtime.engine._resolution_cycle
        # A durable result is written before its provider unit returns (its
        # census still runs): count the parked work once every unit that is
        # not qualification work has ended -- on BASE they never end.
        async def provider_units_ended():
            return not (set(cycle_.units) - cycle_.qualifying)
        await _until(provider_units_ended)
        assert len(cycle_.qualifying) <= 3
        assert len(asyncio.all_tasks()) - baseline <= 1 + 3
        assert not await runtime.repository.artifacts(transfer.id)
        assert provider.max_active <= 3
    finally:
        lock.release()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert await runtime.artifact_payloads(transfer.id) == {f"held-{index}" for index in range(12)}
    assert sorted(provider.entered) == sorted(f"held-{index}" for index in range(12))   # each resolved once


@pytest.mark.asyncio
async def test_a_cycle_ended_between_result_and_decision_decides_from_durable_truth_once(build):
    """Scenario 7. The pass ends (cancelled) after the provider results are
    durable but before any decision ran. The next pass decides each one from
    the durable result exactly once -- no provider call is repeated, nothing
    is lost, and the in-memory hand-off died with its cycle."""
    runtime = await build(concurrency=3)
    provider = runtime.provider
    transfer = await runtime.submit("crash", 4)
    lock = runtime.engine._cohort_locks.setdefault(transfer.id, asyncio.Lock())
    await lock.acquire()
    cycle = _cycle(build, runtime)
    async def all_durable():
        return set((await runtime.request_states(transfer.id)).values()) == {"materializing"}
    await _until(all_durable)
    cycle.cancel()
    await asyncio.gather(cycle, return_exceptions=True)
    lock.release()
    assert runtime.engine._resolution_cycle is None

    await runtime.engine.resolve_pending()
    assert sorted(provider.entered) == [f"crash-{index}" for index in range(4)]
    assert await runtime.artifact_payloads(transfer.id) == {f"crash-{index}" for index in range(4)}
    assert set((await runtime.request_states(transfer.id)).values()) == {"resolved"}


@pytest.mark.asyncio
async def test_a_transfer_deleted_while_its_decisions_wait_is_never_materialized(build):
    """Scenario 8. Deletion lands while the resolved links' decisions wait on
    the cohort lock: once it is released nothing is attached, allocated or
    started for the deleted transfer."""
    runtime = await build(concurrency=2)
    transfer = await runtime.submit("gone", 3)
    lock = runtime.engine._cohort_locks.setdefault(transfer.id, asyncio.Lock())
    await lock.acquire()
    cycle = _cycle(build, runtime)
    async def all_durable():
        return set((await runtime.request_states(transfer.id)).values()) == {"materializing"}
    await _until(all_durable)
    await runtime.engine.delete(transfer.id)
    lock.release()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert not await runtime.repository.artifacts(transfer.id)
    assert (await runtime.repository.get(transfer.id)).state.value == "deleted"
    assert [call for call in runtime.executor.calls if call[0] == "start"] == []


@pytest.mark.asyncio
async def test_a_committed_candidate_is_published_while_unrelated_resolution_is_still_in_flight(build, monkeypatch):
    """Scenario 9 (Contract D). One link's candidate commits while another
    provider's link of the same pass is still held: the transfer's
    authoritative presentation is published through the one targeted
    semantic publisher at once -- not when the pass returns. A burst on the
    same transfer while one publication is in progress coalesces into ONE
    follow-up."""
    import application.service as service_module
    from application.service import ApplicationService

    runtime = await build(concurrency=3, providers=(SLOW, FAST))
    slow, fast = runtime.providers[SLOW], runtime.providers[FAST]
    events: list[tuple[str, dict]] = []
    first_publication = asyncio.Event()
    publication_gate = asyncio.Event()

    async def publish(name, payload):
        events.append((name, payload))
        if name == "torrent_updated" and not first_publication.is_set():
            first_publication.set()
            await publication_gate.wait()
    monkeypatch.setattr(service_module, "publish", publish)
    application = ApplicationService(runtime.engine)

    slow.hold("stuck-0")
    fast_payloads = [f"quick-{index}" for index in range(4)]
    transfer = await runtime.submit_routed("ready", [("stuck-0", SLOW), *((p, FAST) for p in fast_payloads)])
    pass_ = asyncio.create_task(application.resolve_pending())
    build.cycles.append(pass_)

    await asyncio.wait_for(first_publication.wait(), GUARD_SECONDS)
    assert not pass_.done() and "stuck-0" not in slow.finished
    published = [payload for name, payload in events if name == "torrent_updated"]
    assert published[0]["id"] == transfer.id
    # While that publication is in progress the other quick links commit:
    async def all_quick():
        return {*fast_payloads} <= await runtime.artifact_payloads(transfer.id)
    await _until(all_quick)
    publication_gate.set()
    async def follow_up():
        return sum(name == "torrent_updated" for name, _ in events) >= 2
    await _until(follow_up)
    assert sum(name == "torrent_updated" for name, _ in events) == 2, "the burst coalesced into one follow-up"
    assert not pass_.done()

    slow.open()
    await asyncio.wait_for(pass_, GUARD_SECONDS)
    assert application._candidate_drain is None or application._candidate_drain.done()
    latest = [payload for name, payload in events if name == "torrent_updated"][-1]
    assert latest["id"] == transfer.id


# ---------------------------------------------------------------------------
# Transfer 630 shape (field traces 2026-10-14T16:26:09Z / 16:29:27Z): one
# direct-link submission of 20 links -- five host groups x four archive parts
# -- resolved through two debrid providers, one of them slow (TorBox's ~30 s
# connection timeouts), with DDownload part 4 unverifiable. Modelled, never
# replayed: no network, no payloads, deterministic gates.
# ---------------------------------------------------------------------------

_630_HOSTS = ("1fichier.com", "rapidgator.net", "megaup.net", "ddownload.com", "pixeldrain.com")


class _Debrid:
    """A host-claiming debrid fixture whose calls the test may hold; every
    part a sound host serves carries the same strong digest."""

    def __init__(self, identity: str, hosts, wire: dict):
        from test_direct_link_collection_affinity import UrlFixtureProvider
        from transfers.applicability import HostClaim, HostClaimScope, ProviderApplicability

        base = UrlFixtureProvider(identity, host=hosts[0])
        self.descriptor = base.descriptor
        self.applicability = ProviderApplicability(
            specialized_hosts=tuple(HostClaim(host, HostClaimScope.DOMAIN, frozenset({"http", "https"}))
                                    for host in hosts), specialized=True)
        self.wire = wire
        self.gate: asyncio.Event | None = None
        self.entered: list[str] = []
        self.finished: list[str] = []

    async def resolve(self, request):
        from transfers.models import Endpoint, IntegrityMetadata, SourceIdentity, TransferCandidate

        payload = str(request.payload)
        self.entered.append(payload)
        self.wire["active"] += 1
        self.wire["peak"] = max(self.wire["peak"], self.wire["active"])
        try:
            if self.gate is not None:
                await self.gate.wait()
        finally:
            self.wire["active"] -= 1
        self.finished.append(payload)
        unverifiable = payload.endswith("ddownload.com/part4.rar")
        digest = () if unverifiable else (IntegrityMetadata("sha256", (request.name.encode().hex() * 8)[:64]),)
        return ResolutionResult(ResourceState.AVAILABLE, (TransferCandidate(
            request.name, (Endpoint("memory", f"memory:{payload}"),), expected_bytes=4,
            provider_id=self.descriptor.id, integrity=digest,
            source_identity=SourceIdentity("host", payload.split("//")[1].split("/")[0])),))


@pytest.mark.asyncio
async def test_transfer_630_shape_publishes_qualified_parts_while_a_slow_provider_is_stuck(tmp_path, monkeypatch):
    """Field correspondence. The fast provider's three host groups resolve,
    are proven by their strong attestation and are committed -- and each
    commit is published -- while every call of the slow provider is still in
    flight; its stuck calls never hold more than the slots they occupy. Once
    it answers, MegaUp completes every part; DDownload part 4, which carries
    no attestation and whose sample times out, is never bound, never written
    and keeps DDownload out of Common Sources. Provider I/O never exceeds
    the one global ceiling of three."""
    from fake_integrations import MemoryExecutor
    from test_direct_link_collection_affinity import request, submit_collection
    from test_group_common_sources import _detail_group
    from transfers.engine import TransferEngine as DirectEngine
    from transfers.models import ArtifactFingerprint, FingerprintKind
    from transfers.repository import TransferRepository as DirectRepository

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "t630.db")
    await database.init_db()
    repository = DirectRepository()
    registry = IntegrationRegistry()
    wire = {"active": 0, "peak": 0}
    alldebrid = _Debrid("alldebrid-like", ("1fichier.com", "rapidgator.net", "pixeldrain.com"), wire)
    torbox = _Debrid("torbox-like", ("megaup.net", "ddownload.com"), wire)
    torbox.gate = asyncio.Event()                                       # its calls hang, like the observed timeouts
    executor = MemoryExecutor(repository.authorize_execution)
    for item in (alldebrid, torbox, executor):
        (registry.register_executor if item is executor else registry.register_provider)(item)
    now = [1000.0]
    engine = DirectEngine(repository, registry, download_root=str(tmp_path / "payloads"),
                          policy=TransferPolicy(retry_delay=1, adoption_stability_seconds=0,
                                                max_active_executions=32, resolution_concurrency=3),
                          clock=lambda: now[0])
    await engine.initialize()

    async def fingerprint(subject):
        address = subject.candidate.endpoints[0].address
        if address.endswith("ddownload.com/part4.rar"):
            return ArtifactFingerprint(0, "", FingerprintKind.UNAVAILABLE, "timeout", "")
        signature = f"prefix:{subject.candidate.name}"
        return ArtifactFingerprint(4, signature, FingerprintKind.PREFIX_CONTENT_SAMPLE, "range_ignored", signature)
    monkeypatch.setattr(executor, "fingerprint", fingerprint)
    published: list[tuple[int, int]] = []                               # (transfer, slow calls finished so far)
    engine.candidate_publication = lambda transfer_id: published.append((transfer_id, len(torbox.finished)))

    transfer = await submit_collection(engine, *(request(host, f"part{index}.rar")
                                                for host in _630_HOSTS for index in range(1, 5)))
    pass_ = asyncio.create_task(engine.resolve_pending())
    try:
        async def fast_groups_committed():
            hosts = {candidate.endpoints[0].address.split("//")[1].split("/")[0]
                     for artifact in await repository.artifacts(transfer.id) for candidate in artifact.candidates}
            return {"1fichier.com", "rapidgator.net", "pixeldrain.com"} <= hosts
        await _until(fast_groups_committed)
        assert torbox.entered and torbox.finished == [], "the slow provider is still stuck"
        assert published and all(slow_done == 0 for _id, slow_done in published)
        assert {transfer_id for transfer_id, _ in published} == {transfer.id}
        assert not pass_.done()
    finally:
        torbox.gate.set()
    await asyncio.wait_for(pass_, GUARD_SECONDS)
    for _ in range(3):                                                  # bounded proof retries become due
        now[0] += 5
        await engine.resolve_pending()

    artifacts = sorted(await repository.artifacts(transfer.id), key=lambda item: item.candidates[0].name)
    hosts = [sorted(candidate.endpoints[0].address.split("//")[1].split("/")[0] for candidate in artifact.candidates)
             for artifact in artifacts]
    assert [artifact.candidates[0].name for artifact in artifacts] == ["part1.rar", "part2.rar", "part3.rar", "part4.rar"]
    assert hosts[:3] == [sorted(_630_HOSTS)] * 3
    assert hosts[3] == sorted(set(_630_HOSTS) - {"ddownload.com"})      # part 4 never binds DDownload
    held = {item.request.payload: item.state for item in await repository.requests(transfer.id)}
    assert held["https://ddownload.com/part4.rar"] == "materializing"   # held, not independent, not failed
    assert len([call for call in executor.calls if call[0] == "start"]) <= 4   # no writer for the unverified part
    group = await _detail_group(transfer.id)
    # Common Sources: every remaining part has a qualified candidate of the
    # host -- DDownload lacks part 4, so it is never offered.
    assert group["common_hosts"] == sorted(set(_630_HOSTS) - {"ddownload.com"})
    assert wire["peak"] <= 3


@pytest.mark.asyncio
async def test_an_answer_arriving_while_every_slot_is_busy_continues_at_the_next_release(build):
    """Two lanes, one scan: while the only provider slot is busy the scheduler
    still looks at every transfer (qualification work needs no slot). An
    answered question found then must WAIT for a slot -- never be retired from
    the cycle for the lack of one -- and continue at the next legal release,
    while ``x-1`` keeps the same cycle alive."""
    runtime = await build(concurrency=1)
    provider = runtime.provider
    root = "a-0"
    provider.auth.add(root)
    provider.parcels[root] = _members(root, 1)
    a = await runtime.submit("a", 1)
    await runtime.engine.resolve_pending()
    challenge = await runtime.engine.challenges.current(a.id)
    assert challenge is not None
    provider.entered.clear()

    provider.hold("x-0", "x-1")
    await runtime.submit("x", 2)
    cycle = _cycle(build, runtime)
    await provider.wait_entered("x-0")
    await runtime.engine.submit_input(a.id, challenge.id, "username_password",
                                      {"username": "operator", "password": "accepted"})
    # The answer's boundary passes while the slot is still taken.
    await _until(lambda: _async_true(runtime.engine._resolution_cycle is not None
                                     and not runtime.engine._resolution_cycle.opportunity.is_set()))
    provider.open("x-0")                                                 # ONE legal release
    await provider.wait_entered("input:a-0")
    assert not cycle.done() and "x-1" not in provider.finished

    provider.open()
    await asyncio.wait_for(cycle, GUARD_SECONDS)
    assert await runtime.engine.challenges.current(a.id) is None


async def _async_true(value):
    return value
