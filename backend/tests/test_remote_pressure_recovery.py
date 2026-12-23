"""A source that refuses only for now (``policy.remote_source_pressure``).

The file waits at a bounded cadence for as long as the source says so; the
refusals neither spend nor reset a genuine-failure or refresh budget; and any
different evidence takes its ordinary path. Fake provider, executor and clock.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import replace

import pytest

import db.database as database
from fake_integrations import ParcelProvider, distinct_content
from test_opportunistic_recovery import ScriptedExecutor, execution_failure
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, Domain, NormalizedError, Origin, Permanence, Retryability, Stage
from transfers.models import Endpoint, OutcomeKind, ResolutionResult, ResourceState, TransferOutcome, TransferProgress, TransferRequest, TransferState
from transfers.policy import RecoveryAction, RecoveryContext, TransferPolicy
from transfers.recovery_execution import RecoveryTrigger
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

NOW = 50_000.0
NAMES = ("a.bin", "b.bin", "c.bin", "d.bin")
GENUINE = ("consecutive_no_progress_failures", "failures_since_meaningful_progress", "same_signature_failures",
           "failure_signature", "candidate_refreshes", "candidate_switches", "recovery_epoch")


def limited(**facts) -> NormalizedError:
    """The facts an executor reports for a source's temporary rate limit."""
    return replace(NormalizedError(
        Domain.NETWORK, Category.RATE_LIMITED, Stage.EXECUTION, retryability=Retryability.BACKOFF,
        origin=Origin.REMOTE_SOURCE, permanence=Permanence.TEMPORARY, integration_id="memory-copy"), **facts)


CAPACITY = limited(category=Category.CONCURRENCY_LIMITED)


class Refusing(ScriptedExecutor):
    """Refuses every start of a file, or of one address, while a refusal is set for it."""

    def __init__(self, authorize):
        super().__init__(authorize)
        self.refusing: dict[str, NormalizedError] = {}

    async def start(self, request, handle):
        candidate = request.work.subject.candidate
        refusal = self.refusing.get(candidate.name) or self.refusing.get(candidate.endpoints[0].address)
        if refusal is not None:
            self.fail_next(candidate.name, refusal)
        return await super().start(request, handle)


class Alternates(ParcelProvider):
    """Every file has a second, equivalent address."""

    async def resolve(self, request):
        first = self.distinct_candidate(request.name) or self.candidate(request.name)
        second = replace(first, id="", endpoints=(Endpoint("memory", first.endpoints[0].address + "-second"),))
        return ResolutionResult(ResourceState.AVAILABLE, (first, replace(second, id=f"{first.id}-second")))


class Expiring(ParcelProvider):
    lifetime = None

    async def resolve(self, request):
        result = await super().resolve(request)
        return replace(result, candidates=tuple(replace(item, expires_at=self.until()) for item in result.candidates))

    async def refresh(self, candidate):
        self.calls.append(("refresh", candidate.id))
        return ResolutionResult(ResourceState.AVAILABLE, (replace(candidate, expires_at=self.until()),))

    def until(self):
        return self.now[0] + self.lifetime


class Bench:
    def __init__(self, tmp_path, provider, **policy):
        self.root, self.provider, self.now = tmp_path / "payloads", provider, [NOW]
        provider.now = self.now
        self.policy = {"retry_delay": 5.0, "max_active_executions": 8, "adoption_stability_seconds": 0, **policy}
        self.boot()

    def boot(self):
        """A fresh process over the same durable state."""
        self.repository = TransferRepository()
        registry = IntegrationRegistry()
        registry.register_provider(self.provider)
        previous = getattr(self, "executor", None)
        self.executor = Refusing(self.repository.authorize_execution)
        if previous is not None:
            self.executor.jobs, self.executor.refusing = previous.jobs, previous.refusing
            self.executor.started, self.executor.bodies = previous.started, previous.bodies
        registry.register_executor(self.executor)
        self.engine = TransferEngine(self.repository, registry, download_root=str(self.root),
                                     policy=TransferPolicy(**self.policy), clock=lambda: self.now[0])

    async def submit(self, *names):
        for index, name in enumerate(names):
            address = distinct_content(self.provider, self.executor, name, b"%04d" % index)
            self.executor.bodies[address + "-second"] = b"%04d" % index
        await self.engine.initialize()
        self.transfer = await self.engine.submit(
            tuple(TransferRequest("parcel", name, name=name) for name in names), name="group")
        await self.engine.resolve_pending()
        await self.engine.reconcile_executions()

    async def file(self, name):
        (artifact,) = [item for item in await self.repository.artifacts(self.transfer.id) if item.name == name]
        return artifact

    async def context(self, name):
        return await self.repository.recovery_context((await self.file(name)).id)

    async def genuine(self, name):
        context = await self.context(name)
        return {key: context.get(key) for key in GENUINE}

    async def wake(self, name):
        """Go to the file's own retry time; returns how long the wait was."""
        artifact = await self.file(name)
        waited, self.now[0] = artifact.retry_at - self.now[0], max(self.now[0], artifact.retry_at)
        await self.settle()
        return waited

    async def settle(self, passes=2):
        for _ in range(passes):
            await self.engine.reconcile_executions()

    async def state(self):
        return (await self.repository.get(self.transfer.id)).state

    async def shown(self):
        return (await self.repository.presentation(self.transfer.id, details=True))["presentation_status"]

    def refreshes(self):
        return sum(call[0] == "refresh" for call in self.provider.calls)

    async def finish(self, name):
        self.executor.finish((await self.file(name)).execution)
        await self.settle()

    async def outcomes(self):
        """Each failure outcome on record, by the attempt it names."""
        async with database.get_db() as db:
            return [row["attempt_id"] for row in await db.fetchall(
                "SELECT attempt_id FROM transfer_outcomes WHERE transfer_id=? AND kind='failure' ORDER BY id",
                (self.transfer.id,))]

    async def scalar(self, sql, *params):
        async with database.get_db() as db:
            return next(iter((await db.fetchone(sql, params)).values()))


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "pressure.db")

    async def make(*names, provider=None, refusing=None, **policy):
        await database.init_db()
        made = Bench(tmp_path, provider or ParcelProvider(), **policy)
        made.executor.refusing.update(refusing or {})
        await made.submit(*names)
        return made
    return make


@pytest.mark.asyncio
async def test_a_group_outlasts_its_sources_rate_limit_and_completes(bench):
    """The incident's shape: two files download, two are rate limited far past
    the budget that used to end them (three failures, one refresh)."""
    lab = await bench(*NAMES, refusing={"c.bin": limited(), "d.bin": limited()})
    owners = {name: (await lab.file(name)).id for name in NAMES}
    waits = []
    for _ in range(12):
        waits.append(await lab.wake("c.bin"))
        artifact, context = await lab.file("c.bin"), await lab.context("c.bin")
        assert (artifact.state, context["quiescence_reason"]) == ("recovery_wait", "retry_backoff")
        assert context["wake_condition"] == f"retry_at:{artifact.retry_at}"
    assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 300, 300, 300, 300]
    assert lab.refreshes() == 0
    assert (await lab.genuine("c.bin")) == {**dict.fromkeys(GENUINE, 0), "failure_signature": None}
    assert await lab.repository.recovery_budget(owners["c.bin"]) == (0, 0)
    # Healthy files are not held back, and the group says what it is waiting for.
    await lab.finish("a.bin")
    await lab.finish("b.bin")
    assert await lab.shown() == "waiting_for_retry"
    # Every refusal stays on record, once for its attempt.
    attempts = await lab.scalar("SELECT COUNT(*) FROM execution_attempts WHERE artifact_id=?", owners["c.bin"])
    assert attempts == 13
    assert await lab.scalar("""SELECT COUNT(*) FROM transfer_outcomes o JOIN execution_attempts e ON e.id=o.attempt_id
                               WHERE e.artifact_id=? AND o.kind='failure'""", owners["c.bin"]) == attempts
    # Nothing is asked again before its time.
    started = lab.executor.starts("c.bin")
    await lab.settle(5)
    assert lab.executor.starts("c.bin") == started

    lab.executor.refusing.clear()
    for name in ("c.bin", "d.bin"):
        await lab.wake(name)
        await lab.finish(name)
    assert await lab.state() == TransferState.COMPLETED
    assert {name: (await lab.file(name)).id for name in NAMES} == owners
    assert lab.refreshes() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("pressure", [limited(), CAPACITY], ids=["rate-limit", "capacity"])
async def test_pressure_neither_adds_to_nor_resets_a_genuine_failure_streak(bench, pressure):
    lab = await bench("a.bin", refusing={"a.bin": execution_failure(
        retryability=Retryability.BACKOFF, category=Category.TRANSFER_FAILED)})
    before = await lab.genuine("a.bin")
    assert before["consecutive_no_progress_failures"] == before["same_signature_failures"] == 1
    lab.executor.refusing["a.bin"] = pressure
    for _ in range(4):
        await lab.wake("a.bin")
        assert await lab.genuine("a.bin") == before
    # The next genuine failure is the second of its streak, exactly as if the
    # refusals had not happened: the ordinary budget's one refresh.
    lab.executor.refusing["a.bin"] = execution_failure(retryability=Retryability.BACKOFF)
    await lab.wake("a.bin")
    await lab.settle()
    context = await lab.context("a.bin")
    assert context["failures_since_meaningful_progress"] >= 2
    assert lab.refreshes() == 1


@pytest.mark.asyncio
async def test_new_actionable_evidence_ends_the_wait_with_its_own_outcome(bench):
    lab = await bench("a.bin", refusing={"a.bin": limited()})
    for _ in range(5):
        await lab.wake("a.bin")
    lab.executor.refusing["a.bin"] = execution_failure(
        domain=Domain.NETWORK, category=Category.AUTHORIZATION_FAILED, permanence=Permanence.PERMANENT,
        retryability=Retryability.NEVER, origin=Origin.REMOTE_SOURCE)
    await lab.wake("a.bin")
    assert (await lab.file("a.bin")).state == "error"
    assert await lab.shown() != "waiting_for_retry"
    started = lab.executor.starts("a.bin")
    lab.now[0] += 10_000
    await lab.settle()
    assert lab.executor.starts("a.bin") == started


@pytest.mark.asyncio
async def test_a_proven_alternate_is_taken_after_repeated_refusals(bench):
    lab = await bench("a.bin", provider=Alternates(), refusing={"memory:distinct:a.bin": limited()})
    first = await lab.file("a.bin")
    assert (first.selected, len(first.candidates), first.state) == (0, 2, "recovery_wait")
    await lab.wake("a.bin")
    moved = await lab.file("a.bin")
    assert (moved.id, moved.selected, moved.state) == (first.id, 1, "downloading")
    assert lab.refreshes() == 0
    assert await lab.scalar("SELECT COUNT(*) FROM execution_attempts WHERE artifact_id=? AND authorized=1", first.id) == 1
    await lab.finish("a.bin")
    assert await lab.state() == TransferState.COMPLETED


@pytest.mark.asyncio
async def test_a_restart_and_controls_keep_the_scheduled_wait(bench):
    lab = await bench("a.bin", refusing={"a.bin": limited()})
    for _ in range(4):
        await lab.wake("a.bin")
    due, started = (await lab.file("a.bin")).retry_at, lab.executor.starts("a.bin")
    lab.boot()
    await lab.engine.initialize()
    await lab.settle(3)
    assert ((await lab.file("a.bin")).retry_at, lab.executor.starts("a.bin")) == (due, started)
    # Paused past its time, it stays paused; resumed, it asks again.
    await lab.engine.pause(lab.transfer.id)
    lab.now[0] = due + 1
    await lab.settle(3)
    assert lab.executor.starts("a.bin") == started
    await lab.engine.resume(lab.transfer.id)
    await lab.settle(3)
    assert lab.executor.starts("a.bin") == started + 1
    # The row of refusals is durable: the cadence did not start over.
    assert (await lab.file("a.bin")).retry_at - lab.now[0] == 160
    await lab.engine.cancel(lab.transfer.id)
    lab.now[0] += 10_000
    await lab.settle(3)
    assert lab.executor.starts("a.bin") == started + 1


@pytest.mark.asyncio
async def test_simultaneous_wakes_stay_within_ordinary_admission(bench):
    names = [f"f{index}.bin" for index in range(9)]
    lab = await bench(*names, refusing={name: limited() for name in names[:8]}, max_active_executions=2)
    for _ in range(6):
        lab.now[0] += 300
        before = len(lab.executor.started)
        await lab.engine.reconcile_executions()
        assert len(lab.executor.started) - before <= len(names)
        live = await lab.scalar("SELECT COUNT(*) FROM execution_attempts WHERE authorized=1 "
                                "AND state IN ('prepared','queued','running')")
        assert live <= 2
    # The unaffected file was never held back by its neighbours' waits.
    assert (await lab.file("f8.bin")).state == "downloading"


@pytest.mark.asyncio
async def test_a_lifetime_that_ends_while_waiting_is_renewed_outside_the_refresh_budget(bench):
    provider = Expiring()
    provider.lifetime = 400.0
    provider.now = [NOW]
    lab = await bench("a.bin", provider=provider, refusing={"a.bin": limited()})
    for _ in range(12):
        await lab.wake("a.bin")
        await lab.settle()
        assert (await lab.file("a.bin")).state == "recovery_wait"
    assert 3 <= lab.refreshes() <= 12                   # never more than one for each refusal
    assert await lab.repository.recovery_budget((await lab.file("a.bin")).id) == (0, 0)
    assert (await lab.genuine("a.bin"))["candidate_refreshes"] == 0
    # Renewals that bring nothing usable are new evidence: the ordinary expiry path ends them.
    provider.lifetime = -1.0
    for _ in range(4):
        lab.now[0] += 1000
        await lab.settle(3)
    assert (await lab.file("a.bin")).state == "error"
    renewed = lab.refreshes()
    lab.now[0] += 10_000
    await lab.settle(3)
    assert lab.refreshes() == renewed


@pytest.mark.asyncio
async def test_an_interrupted_decision_leaves_no_outcome_and_the_next_records_it_once(bench, monkeypatch):
    lab = await bench("a.bin", refusing={"a.bin": limited()})
    before = await lab.genuine("a.bin")
    append, stopped = lab.repository._append_recovery_audit, []

    async def stop_once(db, transfer_id, artifact_id, transition, **fields):
        if transition == "decision" and not stopped:
            stopped.append(await lab.outcomes())             # what another connection sees: committed facts only
            raise RuntimeError("process ended")
        return await append(db, transfer_id, artifact_id, transition, **fields)

    monkeypatch.setattr(lab.repository, "_append_recovery_audit", stop_once)
    with suppress(RuntimeError):
        await lab.wake("a.bin")
    (seen,) = stopped
    assert len(seen) == 1 and await lab.outcomes() == seen   # the first attempt's alone: nothing half-recorded
    lab.now[0] += 10_000                                     # past the dead process's claim
    lab.boot()
    await lab.engine.initialize()
    await lab.settle(3)
    recorded = await lab.outcomes()
    assert len(recorded) == len(set(recorded)) == lab.executor.starts("a.bin") >= 2
    assert (await lab.file("a.bin")).state == "recovery_wait"
    assert await lab.genuine("a.bin") == before
    assert await lab.repository.recovery_budget((await lab.file("a.bin")).id) == (0, 0)


@pytest.mark.asyncio
async def test_an_attempts_outcome_is_recorded_once_and_only_under_the_current_claim(bench):
    lab = await bench("a.bin", refusing={"a.bin": limited()})
    (attempt,) = await lab.outcomes()
    claim = await lab.repository.claim_recovery((await lab.file("a.bin")).id, RecoveryTrigger.AUTO_RETRY, lab.now[0])

    async def decide(by, name, **facts):
        return await lab.repository.record_phase3_decision(
            by, decision_id=name, action="backoff", reason="test", error=limited(), **facts)

    refusal = TransferOutcome(OutcomeKind.FAILURE, limited())
    # Another decision in between replaces the last decision's name, not the record.
    assert await decide(claim, "executor-wait")
    assert await decide(claim, "again", outcome=refusal, attempt_id=attempt, occurrence=attempt)
    assert await lab.outcomes() == [attempt]
    # A claim no longer current records neither the decision nor the outcome.
    assert not await decide(replace(claim, token="stale"), "late", outcome=refusal, occurrence="unseen")
    assert await lab.outcomes() == [attempt]
    # A refusal before any attempt existed is on record too, once.
    for name in ("first", "second"):
        assert await decide(claim, name, outcome=refusal, occurrence="unseen")
    assert await lab.outcomes() == [attempt, None]


# ── the policy alone ─────────────────────────────────────────────────────────

def test_the_sources_retry_after_is_a_minimum_even_past_the_local_ceiling():
    policy = TransferPolicy(retry_delay=5, max_retry_delay=300)

    def wait(after, refusals):
        return policy.recover(limited(retry_after_seconds=after), RecoveryContext(source_refusals=refusals), NOW).retry_at - NOW
    assert wait(None, 1) == 5 and wait(None, 10_000) == 300
    assert wait(7200, 1) == wait(7200, 50) == 7200
    assert wait(60, 1) == 60 and wait(60, 7) == 300          # never earlier than either


@pytest.mark.parametrize("settings", [
    {"retry_delay": 0}, {"retry_delay": 0.01}, {"max_retry_delay": 0}, {"max_attempts": 0, "retry_delay": 0}])
def test_no_retry_setting_makes_the_wait_a_busy_loop(settings):
    for refusals in (0, 1, 50):
        decision = TransferPolicy(**settings).recover(limited(retry_after_seconds=0),
                                                      RecoveryContext(source_refusals=refusals), NOW)
        assert decision.action == RecoveryAction.BACKOFF and decision.retry_at >= NOW + 5


SPENT = RecoveryContext(consecutive_no_progress_failures=9, same_signature_failures=9, candidate_refreshes=1,
                        can_refresh=True, source_refusals=9)


@pytest.mark.parametrize("facts", [
    {"domain": Domain.PROVIDER, "origin": Origin.PROVIDER},
    {"domain": Domain.PROVIDER, "category": Category.CONCURRENCY_LIMITED},
    {"origin": Origin.EXECUTOR},
    {"permanence": Permanence.UNKNOWN},
    {"stage": Stage.RESOLUTION},
    {"category": Category.READ_TIMEOUT},
    {"category": Category.SOURCE_TEMPORARILY_UNAVAILABLE},
    {"category": Category.CANDIDATE_EXPIRED},
    {"retryability": Retryability.NEVER},
    {"permanence": Permanence.PERMANENT},
    {"domain": Domain.SECURITY},
], ids=lambda facts: "+".join(str(value) for value in facts.values()))
def test_nothing_else_becomes_an_unlimited_wait(facts):
    assert not TransferPolicy().recover(limited(**facts), SPENT, NOW).automatic


def test_stronger_facts_still_decide_first():
    policy = TransferPolicy()
    assert policy.recover(limited(), RecoveryContext(input_required=True), NOW).action == RecoveryAction.WAIT_FOR_OPERATOR
    assert policy.recover(limited(), RecoveryContext(provider_ready=False), NOW).action == RecoveryAction.WAIT_FOR_PROVIDER
    assert policy.recover(limited(), RecoveryContext(quota_held_until=NOW + 9), NOW).reason == "provider_quota_hold"
    moved = policy.recover(limited(), RecoveryContext(source_refusals=2, has_alternate=True), NOW)
    assert (moved.action, moved.reason) == (RecoveryAction.TRY_ALTERNATE_CANDIDATE, "rate_limited_alternate")
