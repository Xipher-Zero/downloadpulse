"""A file whose automatic recovery is exhausted keeps its identity.

Within one live transfer, another source of the same file that resolves later
is still proven against it and joins it, and ordinary recovery then decides
once more with that source available. The shape is the reported one: one
submission of many roots, two hosts per file, the first host rate limited until
recovery is exhausted while other files of the transfer are live.

Process-free: a neutral provider and the in-memory executor over the real
engine, repository, canonical owner and recovery policy.
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

import db.database as database
from fake_integrations import MemoryExecutor
from transfers.applicability import ProviderApplicability
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, Domain, NormalizedError, Origin, Permanence, Retryability, Stage
from transfers.models import (
    ArtifactFingerprint, Capability, Endpoint, FingerprintKind, IntegrationDescriptor, IntegrityMetadata,
    ResolutionResult, ResolverArtifactIdentityEvidence, ResourceState, SourceIdentity, TransferCandidate,
    TransferRequest,
)
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

pytestmark = pytest.mark.asyncio

RATE_LIMITED = NormalizedError(Domain.NETWORK, Category.RATE_LIMITED, Stage.EXECUTION, Retryability.BACKOFF,
                               origin=Origin.REMOTE_SOURCE)
# Exhausts without any alternate being an answer to it (``policy.recover``).
UNRECONCILED = NormalizedError(Domain.RECONCILIATION, Category.RECONCILIATION_FAILED, Stage.EXECUTION,
                               Retryability.BACKOFF, origin=Origin.CORE)
GONE = NormalizedError(Domain.RESOLUTION, Category.SOURCE_NOT_FOUND, Stage.EXECUTION, Retryability.NEVER,
                       origin=Origin.REMOTE_SOURCE, permanence=Permanence.PERMANENT)


@dataclass
class Source:
    """What one submitted link really is: its host, and the facts its resolver states."""
    host: str
    name: str
    size: int = 4
    attested: bool = True
    digest: str = ""


class Hosts:
    descriptor = IntegrationDescriptor("hosts", "Hosts", frozenset({Capability.RESOLVE}),
                                       request_types=frozenset({"link"}))
    applicability = ProviderApplicability()

    def __init__(self, sources):
        self.sources = sources

    async def resolve(self, request):
        source = self.sources[str(request.payload)]
        return ResolutionResult(ResourceState.AVAILABLE, (TransferCandidate(
            source.name, (Endpoint("memory", f"memory:{request.payload}"),), expected_bytes=source.size,
            provider_id="hosts", source_identity=SourceIdentity("host", f"{source.host}/{source.name}"),
            integrity=(IntegrityMetadata("sha256", source.digest),) if source.digest else (),
            resolver_identity_evidence=ResolverArtifactIdentityEvidence(source.name, source.size)
            if source.attested else None),))


class HostExecutor(MemoryExecutor):
    """Starts from a host listed in ``refused`` fail with that host's error."""

    def __init__(self, authorize):
        super().__init__(authorize)
        self.refused = {}
        self.started = []
        self.samples = {}

    async def fingerprint(self, subject):
        host = subject.candidate.source_identity.key.split("/")[0]
        return self.samples.get(host) or ArtifactFingerprint(
            4, f"distinct:{subject.candidate.id}", FingerprintKind.FULL_CONTENT_SAMPLE)

    async def start(self, request, handle):
        source = request.work.subject.candidate.source_identity.key
        self.started.append(source)
        error = self.refused.get(source.split("/")[0])
        self.start_errors = [error] if error else []
        return await super().start(request, handle)


class Lab:
    def __init__(self, tmp_path, sources):
        self.sources, self.root, self.now = sources, tmp_path / "downloads", [1000.0]
        self.boot()

    def boot(self):
        """A fresh process over the same durable state."""
        self.repository = TransferRepository()
        registry = IntegrationRegistry()
        registry.register_provider(Hosts(self.sources))
        self.executor = HostExecutor(self.repository.authorize_execution)
        registry.register_executor(self.executor)
        self.engine = TransferEngine(
            self.repository, registry, download_root=str(self.root),
            policy=TransferPolicy(retry_delay=1.0, adoption_stability_seconds=0, max_active_executions=64),
            clock=lambda: self.now[0])

    async def submit(self):
        await self.engine.initialize()
        self.transfer = await self.engine.submit(
            tuple(TransferRequest("link", key, name=source.name) for key, source in self.sources.items()),
            name="submission", deduplicate=False)
        return self.transfer

    async def resolve(self, *keys):
        records = {str(item.request.payload): item for item in await self.repository.requests(self.transfer.id)}
        for key in keys:
            await self.engine._resolve(records[key])

    async def tick(self, count=1, seconds=10.0):
        for _ in range(count):
            self.now[0] += seconds
            await self.engine.reconcile_executions()

    async def file(self, name):
        """The one material owner of ``name`` (several is a duplicate writer)."""
        (artifact,) = [item for item in await self.repository.artifacts(self.transfer.id) if item.name == name]
        return artifact

    async def request(self, key):
        async with database.get_db() as db:
            for row in await db.fetchall("SELECT * FROM transfer_requests WHERE transfer_id=?", (self.transfer.id,)):
                if f'"{key}"' in row["payload"]:
                    return dict(row)

    async def context(self, name):
        return await self.repository.recovery_context((await self.file(name)).id)

    async def state(self):
        return str((await self.repository.get(self.transfer.id)).state)

    async def authorized(self, artifact_id):
        async with database.get_db() as db:
            return (await db.fetchone(
                "SELECT COUNT(*) AS n FROM execution_attempts WHERE artifact_id=? AND authorized=1", (artifact_id,)))["n"]


async def lab(tmp_path, monkeypatch, sources):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "exhausted.sqlite3")
    await database.init_db()
    made = Lab(tmp_path, sources)
    await made.submit()
    return made


async def exhausted(made, error, *first):
    made.executor.refused["one"] = error
    await made.resolve(*first)
    await made.tick(8)


def pair(**second):
    """File ``f.bin`` on two hosts, beside another live file ``other.bin``."""
    return {"a": Source("one", "f.bin"), "b": Source("two", "f.bin", **second), "c": Source("three", "other.bin")}


async def test_late_mirrors_of_exhausted_files_join_them_and_recovery_advances(tmp_path, monkeypatch):
    names = [f"part{index:02}.rar" for index in range(20)]
    sources = {}
    for name in names:
        sources[f"one-{name}"] = Source("one", name)
        sources[f"two-{name}"] = Source("two", name)
    made = await lab(tmp_path, monkeypatch, sources)
    early, late = names[:3], names[3:]
    for name in early:                              # three pairs are established first
        await made.resolve(f"one-{name}", f"two-{name}")
    established = {name: [str(item.id) for item in (await made.file(name)).candidates] for name in early}
    await made.tick()
    await exhausted(made, RATE_LIMITED, *(f"one-{name}" for name in late))
    owners = {name: await made.file(name) for name in late}
    for name in late:
        assert owners[name].state == "error"
        assert (await made.context(name))["quiescence_reason"] == "recovery_exhausted"
        assert len(owners[name].candidates) == 1
    starts = made.executor.started.count(f"one/{late[0]}")

    await made.resolve(*(f"two-{name}" for name in late))
    for name in late:
        current = await made.file(name)             # one material owner: no second writer
        assert (current.id, len(current.candidates), current.selected) == (owners[name].id, 2, 0)
        assert current.target == owners[name].target
        row = await made.request(f"two-{name}")
        assert (row["state"], row["equivalence_disposition"]) == ("resolved", "recovered")
        assert await made.authorized(current.id) == 0        # attachment starts nothing

    await made.tick()
    assert await made.state() not in {"error", "completed"}
    for name in late:
        current = await made.file(name)
        assert (current.selected, current.execution is not None) == (1, True), name
        assert await made.authorized(current.id) == 1
        assert made.executor.started.count(f"two/{name}") == 1
    assert made.executor.started.count(f"one/{late[0]}") == starts      # the exhausted source is not asked again
    for name in early:
        assert [str(item.id) for item in (await made.file(name)).candidates] == established[name]

    for item in await made.repository.artifacts(made.transfer.id):
        made.executor.finish(item.execution)
    await made.tick(3)
    assert await made.state() == "completed"


@pytest.mark.parametrize("case", ["restart", "pause"])
async def test_the_owed_decision_survives_an_interruption(tmp_path, monkeypatch, case):
    made = await lab(tmp_path, monkeypatch, pair())
    await exhausted(made, RATE_LIMITED, "a", "c")
    await made.resolve("b")
    if case == "restart":
        made.boot()
        made.executor.refused["one"] = RATE_LIMITED
        await made.engine.initialize()
    else:
        await made.engine.pause(made.transfer.id)
        await made.tick(2)
        assert "two/f.bin" not in made.executor.started
        await made.engine.resume(made.transfer.id)
    await made.tick(2)
    current = await made.file("f.bin")
    assert current.selected == 1 and current.execution is not None
    assert made.executor.started.count("two/f.bin") == 1 and await made.authorized(current.id) == 1


async def test_an_alternate_the_policy_does_not_authorize_leaves_the_file_waiting_for_the_operator(
        tmp_path, monkeypatch):
    made = await lab(tmp_path, monkeypatch, pair())
    await exhausted(made, UNRECONCILED, "a", "c")
    owner = await made.file("f.bin")
    before = await made.context("f.bin")
    assert before["quiescence_reason"] == "recovery_exhausted"
    started = len(made.executor.started)

    await made.resolve("b")
    await made.tick(6)
    current, after = await made.file("f.bin"), await made.context("f.bin")
    assert (current.id, len(current.candidates), current.selected, current.state) == (owner.id, 2, 0, "error")
    assert (after["quiescence_reason"], after["wake_condition"], after["decision_action"]) == (
        "recovery_exhausted", "operator_retry", "wait_for_operator")
    assert after["consecutive_no_progress_failures"] == before["consecutive_no_progress_failures"]
    assert len(made.executor.started) == started
    async with database.get_db() as db:             # decided once, not on every tick
        audits = await db.fetchall("SELECT detail FROM application_events WHERE kind='recovery_audit'")
    assert sum('"source_attached"' in row["detail"] and '"transition"' in row["detail"] for row in audits) == 1


async def test_a_quota_held_alternate_is_waited_for_then_used(tmp_path, monkeypatch):
    made = await lab(tmp_path, monkeypatch, pair())
    await exhausted(made, RATE_LIMITED, "a", "c")
    held = [True]
    ordinary = made.engine._quota_held_until

    async def quota(artifact, candidate):
        if held[0] and candidate.source_identity.key.startswith("two/"):
            return made.now[0] + 60
        return await ordinary(artifact, candidate)

    monkeypatch.setattr(made.engine, "_quota_held_until", quota)
    await made.resolve("b")
    await made.tick(3)
    assert (await made.file("f.bin")).state == "recovery_wait" and "two/f.bin" not in made.executor.started
    held[0] = False
    await made.tick()
    assert (await made.file("f.bin")).selected == 1 and made.executor.started.count("two/f.bin") == 1


async def owner_row(made, artifact_id):
    async with database.get_db() as db:
        return dict(await db.fetchone(
            "SELECT status,candidates,selected_candidate,mirror_group_id FROM download_files WHERE id=?", (artifact_id,)))


@pytest.mark.parametrize("case", ["other_name", "other_size", "contradiction", "permanent", "withdrawn", "cancelled"])
async def test_nothing_else_joins_a_stopped_file(tmp_path, monkeypatch, case):
    sources = pair()
    if case == "other_name":
        sources["b"] = Source("two", "g.bin")
    elif case == "other_size":
        sources["b"] = Source("two", "f.bin", size=5)
    elif case == "contradiction":
        sources["a"].digest, sources["b"].digest = "a" * 64, "b" * 64
    made = await lab(tmp_path, monkeypatch, sources)
    await exhausted(made, GONE if case == "permanent" else RATE_LIMITED, "a", "c")
    owner = next(item for item in await made.repository.artifacts(made.transfer.id) if item.name == "f.bin")
    if case == "withdrawn":
        await made.engine.cancel_artifact(made.transfer.id, owner.id)
    elif case == "cancelled":
        await made.engine.cancel(made.transfer.id)
    before = await owner_row(made, owner.id)
    await made.resolve("b")
    await made.tick(3)
    assert await owner_row(made, owner.id) == before
    if case == "cancelled":
        assert await made.state() == "cancelled" and not any(item.startswith("two/") for item in made.executor.started)
    else:
        assert (await made.request("b"))["equivalence_disposition"] != "recovered"
        assert sum(item.startswith("two/") for item in made.executor.started) == 1      # its own copy, as before


async def test_an_ended_transfer_is_never_reopened_by_either_caller(tmp_path, monkeypatch):
    """The one writer refuses in its own transaction, whatever its caller read before."""
    made = await lab(tmp_path, monkeypatch, pair())
    await exhausted(made, RATE_LIMITED, "a", "c")
    owner = next(item for item in await made.repository.artifacts(made.transfer.id) if item.name == "f.bin")
    before = await owner_row(made, owner.id)
    async with database.get_db() as db:
        live = (await db.fetchone("SELECT status FROM torrents WHERE id=?", (made.transfer.id,)))["status"]
    for status in ("completed", "consolidated", "deleted", "cancelled", "error", live):
        async with database.get_db() as db:
            await db.execute("UPDATE torrents SET status=? WHERE id=?", (status, made.transfer.id))
            await db.commit()
        if status == live:
            break
        assert await made.repository.reopen_exhausted_artifact(owner.id) is False, status
        async with database.get_db() as db:
            assert await made.repository.reopen_exhausted_recovery(db, owner.id) is False, status
        assert await owner_row(made, owner.id) == before, status
    assert await made.repository.reopen_exhausted_artifact(owner.id) is True
    assert (await owner_row(made, owner.id))["status"] == "recovery_wait"


async def test_an_unproven_mirror_is_retried_then_downloads_on_its_own(tmp_path, monkeypatch):
    """No proof is not a hold: the exhausted file has no writer to wait for."""
    made = await lab(tmp_path, monkeypatch, pair(attested=False))
    await exhausted(made, RATE_LIMITED, "a", "c")
    made.executor.samples["one"] = ArtifactFingerprint(0, "", kind=FingerprintKind.UNAVAILABLE, reason="timeout")
    owner = await made.file("f.bin")
    await made.resolve("b")
    row = await made.request("b")
    assert (row["state"], row["equivalence_disposition"], row["equivalence_retry_count"]) == (
        "materializing", "pending", 1)
    for _ in range(4):
        made.now[0] += 5
        await made.engine.resolve_pending()
    row = await made.request("b")
    assert row["state"] == "resolved" and row["equivalence_target_artifact_id"] is None
    await made.tick()
    assert made.executor.started.count("two/f.bin") == 1
    assert (await owner_row(made, owner.id))["status"] == "error"


async def test_an_unproven_mirror_that_becomes_provable_joins_the_file(tmp_path, monkeypatch):
    made = await lab(tmp_path, monkeypatch, pair(attested=False))
    same = ArtifactFingerprint(4, "same-content", FingerprintKind.FULL_CONTENT_SAMPLE)
    await exhausted(made, RATE_LIMITED, "a", "c")
    made.executor.samples = {"one": ArtifactFingerprint(0, "", kind=FingerprintKind.UNAVAILABLE, reason="timeout"),
                             "two": same}
    await made.resolve("b")
    made.executor.samples["one"] = same
    made.now[0] += 5
    await made.engine.resolve_pending()
    assert (await made.request("b"))["equivalence_disposition"] == "recovered"
    await made.tick()
    current = await made.file("f.bin")
    assert current.selected == 1 and await made.authorized(current.id) == 1
