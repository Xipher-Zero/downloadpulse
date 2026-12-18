"""Corrective qualification for direct-link collection route affinity and terminal cleanup."""
from __future__ import annotations

import asyncio
import gc
import weakref
from dataclasses import replace

import pytest

import db.database as database
from executors.aria2.translation import native_failure
from fake_integrations import MemoryExecutor
from transfers.applicability import (
    ApplicabilityReadiness,
    HostClaim,
    HostClaimScope,
    ProviderApplicability,
)
from transfers.engine import TransferEngine
from transfers.errors import (
    Category,
    Domain,
    NormalizedError,
    Origin,
    Recovery,
    Retryability,
    Stage,
)
from transfers.models import (
    Capability,
    Endpoint,
    IntegrationDescriptor,
    ResolutionResult,
    ResourceState,
    TransferCandidate,
    TransferRequest,
    TransferState,
)
from transfers.policy import TransferPolicy
from transfers.registry import IntegrationRegistry
from transfers.repository import TransferRepository

pytestmark = pytest.mark.asyncio


class UrlFixtureProvider:
    """Provider-neutral URL fixture with explicit applicability and deterministic responses."""

    def __init__(
        self,
        identity: str,
        *,
        generic: bool = False,
        host: str | None = None,
        unresolved: bool = False,
        priority: int = 0,
    ):
        self.descriptor = IntegrationDescriptor(
            identity,
            identity,
            frozenset({Capability.RESOLVE}),
            request_types=frozenset({"http", "https"}),
            priority=priority,
        )
        claims = () if host is None else (
            HostClaim(host, HostClaimScope.DOMAIN, frozenset({"http", "https"})),
        )
        self.applicability = ProviderApplicability(
            generic_schemes=frozenset({"http", "https"}) if generic else frozenset(),
            specialized_hosts=claims,
            specialized=bool(host) or unresolved,
            readiness=(
                ApplicabilityReadiness.UNRESOLVED
                if unresolved else ApplicabilityReadiness.READY
            ),
        )
        self.calls: list[TransferRequest] = []
        self.fail_payloads: set[str] = set()
        self.no_candidate_payloads: set[str] = set()

    async def resolve(self, request: TransferRequest) -> ResolutionResult:
        self.calls.append(request)
        payload = str(request.payload)
        if payload in self.fail_payloads:
            return ResolutionResult(
                ResourceState.UNKNOWN,
                error=NormalizedError(
                    Domain.PROVIDER,
                    Category.SOURCE_NOT_FOUND,
                    Stage.RESOLUTION,
                    retryability=Retryability.NEVER,
                    recovery=Recovery.FAIL,
                    origin=Origin.REMOTE_SOURCE,
                    integration_id=self.descriptor.id,
                ),
            )
        if payload in self.no_candidate_payloads:
            return ResolutionResult(ResourceState.AVAILABLE)
        return ResolutionResult(
            ResourceState.AVAILABLE,
            (
                TransferCandidate(
                    request.name or "payload.bin",
                    (Endpoint("memory", f"memory:{payload}"),),
                    expected_bytes=4,
                    provider_id=self.descriptor.id,
                ),
            ),
        )


def request(host: str, name: str, *, preferred_provider: str | None = None) -> TransferRequest:
    return TransferRequest(
        "https",
        f"https://{host}/{name}",
        name=name,
        preferred_provider=preferred_provider,
    )


async def build_core(tmp_path, monkeypatch, name: str, *providers: UrlFixtureProvider):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / name)
    await database.init_db()
    repository = TransferRepository()
    registry = IntegrationRegistry()
    for provider in providers:
        registry.register_provider(provider)
    executor = MemoryExecutor(repository.authorize_execution)
    registry.register_executor(executor)
    engine = TransferEngine(
        repository,
        registry,
        download_root=str(tmp_path / "downloads"),
        policy=TransferPolicy(),
    )
    await engine.initialize()
    return repository, registry, executor, engine


async def submit_collection(engine: TransferEngine, *requests: TransferRequest):
    return await engine.submit(
        tuple(requests),
        name="collection",
        source="direct_link",
        deduplicate=False,
    )


@pytest.mark.parametrize("special_first", [True, False])
async def test_one_specialized_sibling_establishes_authority_for_entire_collection_regardless_of_order(
    tmp_path, monkeypatch, special_first
):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, f"affinity-{special_first}.sqlite3", specialized, generic
    )
    special = request("special.test", "special.bin")
    ordinary = request("ordinary.test", "ordinary.bin")
    submitted = (special, ordinary) if special_first else (ordinary, special)
    transfer = await submit_collection(engine, *submitted)

    await engine.resolve_pending()

    assert await repository.collection_route_authority(transfer.id) is True
    # Authority is submission-wide; claimant selection is per root: the
    # sibling no specialized provider claims is unsupported, never generic.
    assert [str(item.payload) for item in specialized.calls] == [str(special.payload)]
    assert generic.calls == []
    roots = {str(item.request.payload): item for item in await repository.requests(transfer.id)}
    assert roots[str(ordinary.payload)].state == "failed"
    assert roots[str(ordinary.payload)].error.category == Category.UNSUPPORTED_REQUEST
    details = await repository.presentation(transfer.id, details=True)
    assert [item["provider_id"] for item in details["route_attempts"]] == ["special"]


async def test_all_generic_collection_preserves_per_request_generic_routing(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "all-generic.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("one.test", "one.bin"),
        request("two.test", "two.bin"),
    )

    await engine.resolve_pending()

    assert await repository.collection_route_authority(transfer.id) is False
    assert specialized.calls == []
    assert len(generic.calls) == 2


async def test_unresolved_specialized_readiness_holds_whole_collection_then_binds(
    tmp_path, monkeypatch
):
    specialized = UrlFixtureProvider("special", unresolved=True)
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "unresolved.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("ordinary.test", "ordinary.bin"),
        request("special.test", "special.bin"),
    )

    await engine.resolve_pending()
    pending = await repository.requests(transfer.id)
    assert specialized.calls == []
    assert generic.calls == []
    assert all(item.state == "pending" and item.attempts == 0 for item in pending)
    assert await repository.collection_route_authority(transfer.id) is False

    specialized.applicability = ProviderApplicability(
        specialized_hosts=(
            HostClaim("special.test", HostClaimScope.DOMAIN, frozenset({"https"})),
        )
    )
    await engine.resolve_pending()

    assert await repository.collection_route_authority(transfer.id) is True
    assert [str(item.payload) for item in specialized.calls] == ["https://special.test/special.bin"]
    assert generic.calls == []


@pytest.mark.parametrize("unavailable", ["disabled", "unhealthy"])
async def test_specialized_unavailable_before_binding(
    tmp_path, monkeypatch, unavailable
):
    """Disabled at submission is no claim: generic routes every root. An
    unhealthy claimant still claims (1.0.18 C6): its readiness failure closes
    generic for the submission and its root waits for it."""
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, f"prebind-{unavailable}.sqlite3", specialized, generic
    )
    if unavailable == "disabled":
        specialized.descriptor = replace(specialized.descriptor, enabled=False)
    else:
        registry.mark_health("special", healthy=False)
    transfer = await submit_collection(
        engine,
        request("special.test", "special.bin"),
        request("ordinary.test", "ordinary.bin"),
    )

    await engine.resolve_pending()

    assert specialized.calls == []
    if unavailable == "disabled":
        assert await repository.collection_route_authority(transfer.id) is False
        assert len(generic.calls) == 2
        return
    assert await repository.collection_route_authority(transfer.id) is True
    assert generic.calls == []
    roots = {str(item.request.payload): item for item in await repository.requests(transfer.id)}
    assert (roots["https://special.test/special.bin"].state, roots["https://special.test/special.bin"].attempts) == (
        "pending", 0)
    assert roots["https://ordinary.test/ordinary.bin"].error.category == Category.UNSUPPORTED_REQUEST


async def test_collection_affinity_survives_repository_and_engine_restart(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "restart.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("special.test", "special.bin"),
        request("ordinary.test", "ordinary.bin"),
    )
    assert await engine._prepare_collection_affinity() == set()
    assert await repository.collection_route_authority(transfer.id) is True
    assert specialized.calls == [] and generic.calls == []

    restarted_repository = TransferRepository()
    restarted_registry = IntegrationRegistry()
    restarted_specialized = UrlFixtureProvider("special", host="special.test")
    restarted_generic = UrlFixtureProvider("generic", generic=True)
    restarted_registry.register_provider(restarted_specialized)
    restarted_registry.register_provider(restarted_generic)
    restarted_registry.register_executor(MemoryExecutor(restarted_repository.authorize_execution))
    restarted_engine = TransferEngine(
        restarted_repository,
        restarted_registry,
        download_root=str(tmp_path / "downloads"),
        policy=TransferPolicy(),
    )
    await restarted_engine.initialize()
    await restarted_engine.resolve_pending()

    assert await restarted_repository.collection_route_authority(transfer.id) is True
    assert [str(item.payload) for item in restarted_specialized.calls] == ["https://special.test/special.bin"]
    assert restarted_generic.calls == []


@pytest.mark.parametrize("unavailable", ["disabled", "unhealthy"])
async def test_bound_collection_never_reopens_generic_competition(
    tmp_path, monkeypatch, unavailable
):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, f"postbind-{unavailable}.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("special.test", "special.bin"),
        request("ordinary.test", "ordinary.bin"),
    )
    assert await engine._prepare_collection_affinity() == set()
    assert await repository.collection_route_authority(transfer.id) is True
    if unavailable == "disabled":
        specialized.descriptor = replace(specialized.descriptor, enabled=False)
    else:
        registry.mark_health("special", healthy=False)

    await engine.resolve_pending()

    assert generic.calls == [] and specialized.calls == []
    assert await repository.collection_route_authority(transfer.id) is True
    roots = {str(item.request.payload): item for item in await repository.requests(transfer.id)}
    special_root = roots["https://special.test/special.bin"]
    ordinary_root = roots["https://ordinary.test/ordinary.bin"]
    assert ordinary_root.state == "failed" and ordinary_root.error.category == Category.UNSUPPORTED_REQUEST
    if unavailable == "disabled":
        # Disabled is no new participation: no specialized claimant remains.
        assert special_root.state == "failed" and special_root.error.category == Category.UNSUPPORTED_REQUEST
    else:
        # Health is transient: the root waits for its claimant, held.
        assert (special_root.state, special_root.error, special_root.attempts) == ("pending", None, 0)


async def test_multiple_specialized_providers_each_take_only_the_roots_they_claim():
    alpha = UrlFixtureProvider("alpha", host="alpha.test", priority=5)
    beta = UrlFixtureProvider("beta", host="beta.test", priority=10)
    registry = IntegrationRegistry()
    registry.register_provider(alpha)
    registry.register_provider(beta)

    requests = (
        request("alpha.test", "a.bin"),
        request("beta.test", "b.bin"),
    )
    assert registry.collection_route_authority(requests) is True
    assert registry.collection_route_authority(tuple(reversed(requests))) is True
    assert registry.provider_for(requests[0], generic_closed=True) is alpha
    assert registry.provider_for(requests[1], generic_closed=True) is beta

    # A preference never hands a root to a provider that does not claim it.
    preferred = request("beta.test", "b.bin", preferred_provider="alpha")
    assert registry.provider_for(preferred, generic_closed=True) is beta


async def test_single_link_direct_link_submission_is_owned_by_its_specialized_claim(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "single.sqlite3", specialized, generic
    )
    transfer = await submit_collection(engine, request("special.test", "single.bin"))

    await engine.resolve_pending()

    # One root is a submission too (1.0.18 C6): its claim closes generic.
    assert await repository.collection_route_authority(transfer.id) is True
    assert len(specialized.calls) == 1
    assert generic.calls == []


async def test_historical_route_history_is_not_reinterpreted_by_new_affinity(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", unresolved=True)
    generic = UrlFixtureProvider("generic", generic=True)
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "historical.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("one.test", "one.bin"),
        request("two.test", "two.bin"),
    )
    records = await repository.requests(transfer.id)
    attempt = await repository.begin_resolution(records[0].id, "generic")
    assert attempt is not None

    blocked = await engine._prepare_collection_affinity()

    assert blocked == set()
    assert await repository.collection_route_authority(transfer.id) is False
    assert await repository.bound_route_provider(records[0].id) == "generic"


async def test_mixed_source_outcomes_complete_when_one_canonical_payload_succeeds(
    tmp_path, monkeypatch
):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    failed = request("ordinary.test", "failed.bin")
    specialized.fail_payloads.add(str(failed.payload))
    repository, _registry, executor, engine = await build_core(
        tmp_path, monkeypatch, "mixed-outcome.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("special.test", "success.bin"),
        failed,
    )

    await engine.tick()
    artifacts = await repository.artifacts(transfer.id)
    assert len(artifacts) == 1
    assert artifacts[0].execution is not None
    executor.finish(artifacts[0].execution)
    await engine.tick()

    current = await repository.get(transfer.id)
    requests = await repository.requests(transfer.id)
    assert current.state == TransferState.COMPLETED
    assert any(item.state == "failed" and item.error for item in requests)
    assert generic.calls == []


async def test_all_collection_sources_failed_produces_truthful_transfer_failure(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    first = request("special.test", "one.bin")
    second = request("ordinary.test", "two.bin")
    specialized.fail_payloads.update({str(first.payload), str(second.payload)})
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "all-failed.sqlite3", specialized, generic
    )
    transfer = await submit_collection(engine, first, second)

    await engine.resolve_pending()

    current = await repository.get(transfer.id)
    assert current.state == TransferState.FAILED
    assert current.error is not None
    assert current.error.category == Category.SOURCE_NOT_FOUND
    assert await repository.artifacts(transfer.id) == ()
    assert generic.calls == []


async def test_no_candidate_failure_never_creates_bogus_artifact(tmp_path, monkeypatch):
    specialized = UrlFixtureProvider("special", host="special.test")
    generic = UrlFixtureProvider("generic", generic=True)
    ordinary = request("special.test", "none.bin")
    specialized.no_candidate_payloads.add(str(ordinary.payload))
    repository, _registry, _executor, engine = await build_core(
        tmp_path, monkeypatch, "no-candidate.sqlite3", specialized, generic
    )
    transfer = await submit_collection(
        engine,
        request("special.test", "special.bin"),
        ordinary,
    )

    await engine.resolve_pending()

    requests = await repository.requests(transfer.id)
    assert any(item.error and item.error.category == Category.NO_TRANSFER_CANDIDATE for item in requests)
    assert len(await repository.artifacts(transfer.id)) == 1
    assert generic.calls == []


async def test_unknown_aria2_failure_has_useful_primary_message_and_sanitized_diagnostic():
    error = native_failure(
        "987654",
        "native failure token=secret https://download.example/file?cap=opaque",
        secrets=("secret",),
    )

    assert error.category == Category.UNMAPPED_EXECUTOR_ERROR
    assert error.message == "Download failed"
    advanced = error.as_dict(diagnostics=True)
    assert advanced["native_code"] == "987654"
    assert "secret" not in advanced["diagnostic"]
    assert "download.example" not in advanced["diagnostic"]
    assert error.retryability == Retryability.UNKNOWN


# DP 1.0.12 canonical lifecycle/recovery/completion rework (CANON-001
# closure): the two tests formerly here
# (test_terminal_remote_source_cleanup_occurs_only_after_writer_revocation /
# test_terminal_cleanup_does_not_run_when_writer_revocation_is_rejected)
# unit-tested transfers._engine_recovery.TransferEngine._terminal_recovery in
# isolation via object.__new__(TransferEngine), bypassing the real
# composition/MRO entirely. That isolation hid that this exact
# behavior -- retiring partial bytes only after a confirmed durable terminal
# transition -- was ALREADY shadowed in production:
# transfers.convergence_engine.TransferEngine's own FAIL_PERMANENTLY branch
# (the only one production ever reaches) has never called retire_partial at
# all. Deleting the duplicate lower implementation removes no real production
# coverage; there is no equivalent to migrate these tests to, since the
# canonical owner does not retire partial bytes on terminal failure. Whether
# it should is a separate, out-of-scope architectural question, noted as a
# residual risk rather than fixed here.


# ---------------------------------------------------------------------------
# DP 1.0.12 leveling remediation (ARCH-002): bounded keyed-lock lifetime.
#
# transfers._engine_recovery.TransferEngine._collection_affinity_locks /
# _cohort_locks are WeakValueDictionary maps (mirroring transfers._engine_base
# .TransferEngine's own _transfer_locks / _execution_convergence_locks): a
# caller holding/awaiting a lock keeps the strong local reference that keeps
# its map entry alive; once every holder/waiter for a key is gone, the entry
# can be collected instead of retaining one asyncio.Lock per transfer/cohort
# id for the life of a long-running process. This is the best exact owner for
# this proof (not test_workspace4_cohort_exit_gate.py, which is a cohort
# *behavior* test, not an engine-lock-lifetime one): both locks live on the
# same engine class exercised throughout this file, and it already imports
# transfers._engine_recovery for the retire_partial seam above.
# ---------------------------------------------------------------------------


async def test_collection_affinity_lock_is_shared_by_identity_while_held(tmp_path, monkeypatch):
    _repository, _registry, _executor, engine = await build_core(tmp_path, monkeypatch, "arch002-collection.db")

    lock_a = engine._collection_affinity_lock(101)
    lock_b = engine._collection_affinity_lock(101)
    assert lock_a is lock_b

    ref = weakref.ref(lock_a)
    del lock_a, lock_b
    gc.collect()
    assert ref() is None
    assert 101 not in dict(engine._collection_affinity_locks)


async def test_collection_affinity_locks_do_not_retain_quiescent_keys_under_load(tmp_path, monkeypatch):
    _repository, _registry, _executor, engine = await build_core(tmp_path, monkeypatch, "arch002-collection-load.db")

    for transfer_id in range(5000):
        lock = engine._collection_affinity_lock(transfer_id)
        del lock  # no strong reference retained beyond this call
    gc.collect()
    assert len(engine._collection_affinity_locks) == 0


async def test_collection_affinity_lock_serializes_a_concurrent_waiter_on_the_same_object(tmp_path, monkeypatch):
    """A waiter requesting the same key while the lock is held must resolve
    to the SAME object and therefore actually block -- a replacement lock
    (the exact race this WeakValueDictionary design avoids) would let the
    waiter proceed immediately instead of serializing behind the holder."""
    _repository, _registry, _executor, engine = await build_core(tmp_path, monkeypatch, "arch002-collection-wait.db")
    order = []

    async def holder():
        lock = engine._collection_affinity_lock(303)
        async with lock:
            order.append("holder-acquired")
            await asyncio.sleep(0.01)
            order.append("holder-released")

    async def waiter():
        await asyncio.sleep(0)
        lock = engine._collection_affinity_lock(303)
        async with lock:
            order.append("waiter-acquired")

    await asyncio.gather(holder(), waiter())
    assert order == ["holder-acquired", "holder-released", "waiter-acquired"]


async def test_cohort_lock_is_shared_by_identity_while_held(tmp_path, monkeypatch):
    _repository, _registry, _executor, engine = await build_core(tmp_path, monkeypatch, "arch002-cohort.db")

    lock_a = engine._cohort_locks.setdefault(202, asyncio.Lock())
    lock_b = engine._cohort_locks.setdefault(202, asyncio.Lock())
    assert lock_a is lock_b

    ref = weakref.ref(lock_a)
    del lock_a, lock_b
    gc.collect()
    assert ref() is None
    assert 202 not in dict(engine._cohort_locks)


async def test_cohort_locks_do_not_retain_quiescent_keys_under_load(tmp_path, monkeypatch):
    _repository, _registry, _executor, engine = await build_core(tmp_path, monkeypatch, "arch002-cohort-load.db")

    for transfer_id in range(5000):
        lock = engine._cohort_locks.setdefault(transfer_id, asyncio.Lock())
        del lock
    gc.collect()
    assert len(engine._cohort_locks) == 0
