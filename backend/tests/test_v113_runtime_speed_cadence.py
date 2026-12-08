"""1.0.13: the operator-facing speed follows the one core throughput fact at
presentation cadence, never at the reconcile cycle's cadence.

Transfer 462 characterization (real container, unified multi-source load):
``/execution/runtime-status`` answered in 3.6 ms p50 (23 ms max) and the
occupancy query took 0.06 ms, yet the speed changed only every 2.1 s -- exactly
once per execution reconcile cycle (the 2 s policy interval plus ~150 ms of
cycle work). The meter was rebuilt only at the end of each whole
repository-backed cycle, so the volatile fact was hostage to it.

The one core owner now also samples that same rule between cycles,
from the live writers alone (bounded by the execution width), without waiting
for the cycle; the same observation persists only factual nonterminal
activity, guarded. The presentation read of it is pure memory and never waits
for the slower repository-backed occupancy fact.
"""
from __future__ import annotations
import math

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

import db.database as database
from executor_fakes import LedgerExecutor, LedgerProvider
from transfers.convergence_engine import TransferEngine
from transfers.models import ExecutionState, TransferRequest
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

MIB = 1024 * 1024


@pytest_asyncio.fixture
async def acquiring(tmp_path, monkeypatch):
    """One engine with one per-execution-rate executor whose job is acquiring."""
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "state.db")
    await database.init_db()
    repository, registry = TransferRepository(), IntegrationRegistry()
    executor = LedgerExecutor(repository.authorize_execution)
    registry.register_provider(LedgerProvider())
    registry.register_executor(executor)
    now = [1000.0]
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "payloads"), clock=lambda: now[0],
                            policy=TransferPolicy(retry_delay=1, adoption_stability_seconds=0,
                                                  max_active_executions=4))
    await engine.initialize()
    await engine.submit((TransferRequest("ledger", "movie", name="movie"),), name="movie", deduplicate=False)
    for _ in range(6):
        await engine.tick()
    assert executor.jobs, "the fixture job never started"
    return SimpleNamespace(engine=engine, repository=repository, executor=executor)


class SteppedClock:
    def __init__(self, start):
        self.now = float(start)

    def __call__(self):
        return self.now


async def _moving(acquiring, bytes_per_second, observe, seconds=4.0):
    """The job acquires at ``bytes_per_second`` -- counter evidence, one
    observation pass every half second -- for a whole trailing window."""
    meter = acquiring.engine.throughput
    if not isinstance(meter.clock, SteppedClock):
        meter.clock = SteppedClock(math.floor(meter.clock()) + 2)
    for _ in range(int(seconds / 0.5)):
        for job in acquiring.executor.jobs.values():
            job.state = ExecutionState.RUNNING
            job.progress = job.progress.__class__(64 * MIB, job.progress.completed_bytes + bytes_per_second // 2, 1)
        meter.clock.now += 0.5
        await observe()


@pytest.mark.asyncio
async def test_the_throughput_fact_follows_the_executor_between_reconcile_cycles(acquiring):
    await _moving(acquiring, 2 * MIB, acquiring.engine.reconcile_executions)
    assert acquiring.engine.throughput.current() == 2 * MIB
    # The executor's pace changes; no reconcile cycle runs.
    await _moving(acquiring, 7 * MIB, acquiring.engine.sample_throughput)
    assert acquiring.engine.throughput.current() == 7 * MIB, "speed stayed hostage to the reconcile cycle"


@pytest.mark.asyncio
async def test_sampling_reads_only_the_live_writers_never_the_decomposition(acquiring, monkeypatch):
    await _moving(acquiring, 1 * MIB, acquiring.engine.reconcile_executions)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("throughput sampling walked transfers or artifacts")
    for name in ("active", "artifacts", "occupied_execution_slots", "executions"):
        monkeypatch.setattr(acquiring.repository, name, forbidden)
    await _moving(acquiring, 3 * MIB, acquiring.engine.sample_throughput)
    assert acquiring.engine.throughput.current() == 3 * MIB


@pytest.mark.asyncio
async def test_sampling_never_revives_an_executor_the_cycle_found_idle(acquiring):
    for job in acquiring.executor.jobs.values():
        job.activity = job.activity.__class__(network_active=False, bandwidth_reservation_required=True,
                                              progress_expected=False)
    await acquiring.engine.reconcile_executions()
    assert acquiring.engine.throughput.current() == 0
    await acquiring.engine.sample_throughput()
    assert acquiring.engine.throughput.current() == 0


@pytest.mark.asyncio
async def test_sampling_never_waits_for_the_reconcile_cycle(acquiring):
    await _moving(acquiring, 1 * MIB, acquiring.engine.reconcile_executions)
    async with acquiring.engine._execution_cycle_lock:               # a long cycle is running
        await asyncio.wait_for(_moving(acquiring, 5 * MIB, acquiring.engine.sample_throughput), 1)
        assert acquiring.engine.throughput.current() == 5 * MIB


@pytest.mark.asyncio
async def test_the_fast_observation_reads_no_projection_while_no_writer_is_live(acquiring, monkeypatch):
    """1.0.3 WS7 (idle CPU): with no live writer a fast observation feeds the
    meter its empty sample and reads no active projection; with one, the
    projection is read BEFORE the sample persists the writer's progress, so
    the progress it persisted is published."""
    import application.service as service_module
    from application.service import ApplicationService

    published = []

    async def publish(kind, payload):
        published.append((kind, payload))
    monkeypatch.setattr(service_module, "publish", publish)
    reads = []
    active = acquiring.repository.active

    async def counted(*args, **kwargs):
        transfers = await active(*args, **kwargs)
        reads.append(tuple(transfer.active_execution_progress for transfer in transfers))
        return transfers
    monkeypatch.setattr(acquiring.repository, "active", counted)
    application = ApplicationService(acquiring.engine)
    transfer_id = (await active())[0].id

    await _moving(acquiring, 2 * MIB, application.observe_live_executions)
    published.clear()
    reads.clear()
    await _moving(acquiring, 2 * MIB, application.observe_live_executions, seconds=0.5)
    before, after = reads                                    # read once before the sample persisted, once after
    assert before != after, "the projection was read after the sample persisted the progress"
    [(kind, payload)] = published
    [item] = payload["items"]
    assert kind == "torrent_updated" and item["id"] == transfer_id and not item["status_changed"]
    assert acquiring.engine.throughput.current() == 2 * MIB

    await acquiring.engine.cancel(transfer_id)
    assert await acquiring.repository.live_execution_handles() == ()
    assert acquiring.engine.throughput.current() == 2 * MIB  # nothing has fed the meter since
    published.clear()
    reads.clear()
    acquiring.engine.throughput.clock.now += 0.5             # the next tick, half a second on
    await application.observe_live_executions()
    assert reads == [] and published == []
    assert acquiring.engine.throughput.current() == 0        # the meter still decays


# ── RED 1A: the speed read never waits for the slower occupancy fact ─────────

@pytest.mark.asyncio
async def test_the_speed_projection_is_delivered_while_occupancy_is_blocked():
    from application.service import ApplicationService

    blocked = asyncio.Event()

    async def occupancy(now, **_kwargs):
        await blocked.wait()  # a slow repository-backed runtime fact
        return 1

    engine = SimpleNamespace(throughput=SimpleNamespace(current=lambda: 6 * MIB, sustained_peak=None),
                             runtime=SimpleNamespace(configured=10 * MIB), clock=lambda: 1000.0,
                             repository=SimpleNamespace(occupied_execution_slots=occupancy))
    service = ApplicationService(engine)
    # The occupancy read never answers until released below, so a speed read that waited
    # for it could not finish at all: the bound is a hang guard, not a timing oracle.
    speed = await asyncio.wait_for(service.execution_throughput(), 10)
    assert not blocked.is_set()
    assert speed == {"download_bytes_per_second": 6 * MIB, "sustained_peak_bytes_per_second": None,
                     "max_download_bytes_per_second": 10 * MIB}
    # The slower facts keep their own, unchanged projection.
    blocked.set()
    status = await service.execution_runtime_status()
    assert status["active_execution_slots"] == 1 and status["download_bytes_per_second"] == 6 * MIB


@pytest.mark.asyncio
async def test_a_neutral_speed_route_exists_beside_the_runtime_status_route():
    from api import routes

    async def throughput():
        return {"download_bytes_per_second": 4096, "max_download_bytes_per_second": 0}
    result = await routes.get_execution_throughput(application=SimpleNamespace(execution_throughput=throughput))
    assert result == {"ok": True, "download_bytes_per_second": 4096, "max_download_bytes_per_second": 0}


# ── the sustained peak: the heartbeat's historical reference ────────────────

@pytest.mark.asyncio
async def test_a_sustained_peak_is_recorded_durably_and_projected_from_memory(acquiring, tmp_path):
    from application.service import ApplicationService

    engine = acquiring.engine
    assert engine.throughput.sustained_peak is None, "a new installation has no sustained peak"
    await _moving(acquiring, 8 * MIB, engine.sample_throughput, seconds=31)
    assert engine.throughput.sustained_peak == 8 * MIB
    # Written when it clears the last written value by 2%: within 2% of the peak.
    stored = await acquiring.repository.throughput_sustained_peak()
    assert stored == pytest.approx(8 * MIB, rel=0.02)
    speed = await ApplicationService(engine).execution_throughput()
    assert speed["sustained_peak_bytes_per_second"] == 8 * MIB
    # Slower activity, then none, never lowers it.
    await _moving(acquiring, 2 * MIB, engine.sample_throughput, seconds=31)
    await _moving(acquiring, 0, engine.sample_throughput, seconds=31)
    assert engine.throughput.sustained_peak == 8 * MIB
    assert await acquiring.repository.throughput_sustained_peak() == stored
    # A higher sustained rate raises it; a restart reads it back.
    await _moving(acquiring, 11 * MIB, engine.sample_throughput, seconds=31)
    stored = await acquiring.repository.throughput_sustained_peak()
    assert stored == pytest.approx(11 * MIB, rel=0.02)
    reborn = TransferEngine(acquiring.repository, engine.registry, download_root=str(tmp_path / "payloads"),
                            clock=engine.clock, policy=engine.policy)
    await reborn.initialize()
    assert reborn.throughput.sustained_peak == stored


@pytest.mark.asyncio
async def test_the_durable_sustained_peak_only_ever_rises(acquiring):
    repository = acquiring.repository
    await repository.raise_throughput_sustained_peak(42 * MIB)
    await repository.raise_throughput_sustained_peak(30 * MIB)
    assert await repository.throughput_sustained_peak() == 42 * MIB
    await repository.raise_throughput_sustained_peak(55 * MIB)
    assert await repository.throughput_sustained_peak() == 55 * MIB


# ── the sampling cadence is core's, and bounded ─────────────────────────────

@pytest.mark.asyncio
async def test_the_scheduler_samples_throughput_at_presentation_cadence(monkeypatch):
    from core import scheduler

    # The loop's own clock and sleep, stepped by the test (QUALIFICATION_DETERMINISM):
    # each sample's work takes the time given, and each sleep is exactly what it asks.
    from transfers.runtime_telemetry import THROUGHPUT_SAMPLE_SECONDS as CADENCE
    now = [100.0]
    work = iter([0.1, 0.0, CADENCE + 0.3, 0.2])
    starts, sleeps = [], []

    async def sample():
        starts.append(now[0])
        now[0] += next(work)

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "application", SimpleNamespace(observe_live_executions=sample))
    monkeypatch.setattr(scheduler, "_application_storage_ready", lambda: True)
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(scheduler, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await scheduler.throughput_sampling_loop()
    # The sample's own time is taken out of the wait, so samples start one cadence apart;
    # one slower than the cadence is followed by the 0.05 s floor, never a wait of its own length.
    assert sleeps == pytest.approx([CADENCE - 0.1, CADENCE, 0.05, CADENCE - 0.2])
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps == pytest.approx([CADENCE, CADENCE, CADENCE + 0.3 + 0.05])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["sample_throughput", "reconcile_executions"])
async def test_a_slow_observation_is_timed_when_its_counters_were_read(acquiring, monkeypatch, path):
    """1 MiB/s, observed through an answer that takes 1.5 s to arrive: the
    counter is as of the answer, so the elapsed time must be too -- timing it
    from the request would report 4 MiB/s."""
    meter = acquiring.engine.throughput
    clock = meter.clock = SteppedClock(math.floor(meter.clock()) + 2)
    began = clock.now
    observe_many = acquiring.executor.observe_many
    latency = [0.0]

    async def slow(handles):
        clock.now += latency[0]                                       # the answer arrives later...
        for job in acquiring.executor.jobs.values():                  # ...with the counter as of then
            job.state = ExecutionState.RUNNING
            job.progress = job.progress.__class__(64 * MIB, int((clock.now - began) * MIB), 1)
        return await observe_many(handles)

    monkeypatch.setattr(acquiring.executor, "observe_many", slow)
    await getattr(acquiring.engine, path)()
    clock.now += 0.5
    latency[0] = 1.5
    await getattr(acquiring.engine, path)()
    assert meter.current() == MIB


@pytest.mark.parametrize("started, tick_gap", [(2032.545, 0.048), (59.171, 0.038)])
def test_an_exact_sustained_rate_is_its_peak_however_the_clock_runs(started, tick_gap):
    """The sustained window is interpolated in floating-point time: an exact
    8 MiB/s comes out a hair below on some clocks (here, a freshly started
    machine's monotonic clock after a few real ticks), and the peak is that
    rate to the nearest byte/second -- never one less."""
    from transfers.runtime_telemetry import ExecutionThroughputMeter

    real = [started]
    meter = ExecutionThroughputMeter(clock=lambda: real[0])
    completed = 0
    for _ in range(6):                                   # ticks on the real clock first
        real[0] += tick_gap
        meter.record({"job": (real[0], completed)})
    stepped = SteppedClock(real[0] + tick_gap + 1)
    meter.clock = stepped
    for _ in range(62):                                  # then 31 s at 8 MiB/s
        completed += 8 * MIB // 2
        stepped.now += 0.5
        meter.record({"job": (stepped.now, completed)})
    assert meter.sustained() != 8 * MIB, "this clock no longer exercises the floating-point edge"
    assert meter.raise_sustained_peak() == 8 * MIB
