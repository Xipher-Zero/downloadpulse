"""Completed canonical material satisfies an equal standalone object (DP 1.0.14).

A new single-object request whose content is PROVEN equal to valid, present,
eligible completed material lands on that material -- whatever its name, host,
URL or request fingerprint -- with no second acquisition. The proof is the
existing individual proof: the completed artifact's CURRENT local material and
the incoming route sampled with one geometry (first + last window and the total
length), equal at FULL_CONTENT_SAMPLE. Anything less -- a prefix, an unavailable
or unsupported proof, a name/size coincidence -- is ordinary acquisition at
once, with the reason on the request; a contradiction is recorded as one.

Every integration is a deterministic fixture: payload bytes are hand-built,
the executor samples them through the shared offset-window geometry, and an
independent digest oracle below recomputes the expected signature.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

import db.database as database
from application.observability import Observability
from fake_integrations import MemoryExecutor, ParcelProvider
from services import account_notifications
from services.artifact_sampling import offset_fingerprint, unavailable
from transfers.canonical import COMPLETED_MATERIAL_SETTLEMENT
from transfers.convergence_engine import TransferEngine
from transfers.downloads_read_model import downloads_page
from transfers.demand_fulfilment import fulfilment
from transfers.mirrors import _presampling_evidence, pairing_failure
from transfers.models import (
    ArtifactFingerprint, Endpoint, ExecutionState, FingerprintKind, IntegrityMetadata, ResolutionResult,
    ResourceState,
    SubmissionDemand, TransferCandidate, TransferProgress, TransferRequest, TransferState,
)
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

pytestmark = pytest.mark.asyncio

WINDOW = 64 * 1024


def payload(seed: int, size: int = 3 * WINDOW + 123) -> bytes:
    """Hand-built bytes: distinct first, middle and last regions per seed."""
    return bytes((seed * 31 + index * 7 + index // 997) % 251 for index in range(size))


def oracle(body: bytes) -> str:
    """Independent FULL_CONTENT_SAMPLE signature: sha256 over the total length,
    the first window and the last window -- recomputed here, not imported."""
    total = len(body)
    first = body[:WINDOW]
    last = body[max(0, total - WINDOW):]
    digest = hashlib.sha256(str(total).encode() + b"\0" + first)
    if total > WINDOW:
        digest.update(b"\0" + last)
    return digest.hexdigest()


class ObjectProvider(ParcelProvider):
    """A generic-shaped direct-link fixture: each request names one remote
    object address; the reported name and size are what the test sets (an
    unknown size is 0). ``mirrors`` gives an address further alternative
    sources of the same requested object; ``names`` the name one source
    reports, where it differs from the request's."""

    def __init__(self):
        super().__init__("object-lab")
        self.sizes = {}
        self.transient = set()
        self.digests = {}
        self.mirrors = {}
        self.names = {}

    def candidate(self, name="payload.bin", *, payload="parcel"):
        endpoint = Endpoint("memory", payload, transient=payload in self.transient)
        return TransferCandidate(name, (endpoint,), expected_bytes=self.sizes.get(payload, 0),
                                 provider_id=self.descriptor.id,
                                 integrity=tuple(IntegrityMetadata(*item) for item in self.digests.get(payload, ())))

    async def resolve(self, request):
        self.calls.append(("resolve", request.payload))
        return ResolutionResult(ResourceState.AVAILABLE, tuple(
            self.candidate(self.names.get(address, request.name), payload=address)
            for address in (request.payload, *self.mirrors.get(request.payload, ()))))


class ContentExecutor(MemoryExecutor):
    """Copies a remote object's bytes; samples them through the shared
    offset-window proof as a range-capable transport would. ``no_ranges``
    addresses answer a prefix only (no reliable last window)."""

    def __init__(self, authorize, objects):
        super().__init__(authorize)
        self.objects = objects
        self.sampled = []
        self.no_ranges = set()
        self.unreadable = set()

    async def fingerprint(self, subject):
        candidate = subject.candidate
        address = candidate.endpoints[0].address
        self.sampled.append(address)
        body = self.objects.get(address)
        if address in self.unreadable:
            return ArtifactFingerprint(*unavailable("timeout"))
        if body is None:
            return ArtifactFingerprint(*unavailable("sampler_unavailable"))

        async def read(offset, count):
            if address in self.no_ranges and offset > 0:
                return None
            return body[offset:offset + count]

        return ArtifactFingerprint(*await offset_fingerprint(len(body), read))

    def finish(self, handle, *, materialize=True):
        current = self.jobs[handle.attempt_id]
        handle = current.handle
        target = Path(handle.correlation["destination"])
        body = self.objects[self.addresses[handle.attempt_id]]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        self.jobs[handle.attempt_id] = replace(
            current, state=ExecutionState.SUCCEEDED, progress=TransferProgress(len(body), len(body)),
            controls=frozenset(), materialization=self.file_result(handle, len(body)))

    async def start(self, request, handle):
        """Report the real object's length as the execution total."""
        result = await super().start(request, handle)
        body = self.objects.get(self.addresses.get(handle.attempt_id, ""), b"")
        if body and result.state == ExecutionState.RUNNING:
            result = replace(result, progress=TransferProgress(len(body), 1, 1))
            self.jobs[handle.attempt_id] = result
        return result

    def prepare(self, request):
        self.addresses = getattr(self, "addresses", {})
        self.addresses[request.attempt_id] = request.work.subject.candidate.endpoints[0].address
        return super().prepare(request)


async def build(tmp_path, engine_class=TransferEngine):
    repository = TransferRepository()
    registry = IntegrationRegistry()
    provider = ObjectProvider()
    registry.register_provider(provider)
    objects = {}
    executor = ContentExecutor(repository.authorize_execution, objects)
    registry.register_executor(executor)
    now = [1000.0]
    engine = engine_class(repository, registry, download_root=str(tmp_path / "payloads"),
                          policy=TransferPolicy(retry_delay=0, adoption_stability_seconds=0, max_attempts=3),
                          clock=lambda: now[0], material_sampler=offset_fingerprint)
    await engine.initialize()
    return SimpleNamespace(engine=engine, repository=repository, provider=provider, executor=executor,
                           objects=objects, now=now)


@pytest_asyncio.fixture
async def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "state.db")
    await database.init_db()


async def submit(core, address, name, *, account="alice"):
    request = TransferRequest("parcel", address, name=name, fingerprint=f"request:{address}:{name}")
    return await core.engine.submit((request,), name=name, demand=SubmissionDemand(account))


async def settle(core, transfer_id, cycles=10):
    for _ in range(cycles):
        await core.engine.tick()
        for attempt in await core.repository.executions(transfer_id):
            if attempt.state not in {"succeeded", "failed", "absent", "cancelled"}:
                core.executor.finish(attempt.handle)
        core.now[0] += 5
        if (await core.repository.get(transfer_id)).state in {TransferState.COMPLETED, TransferState.CONSOLIDATED}:
            return


async def completed(core, address="host-a.example/f/7Qx", name="Show.S01E01.mkv", body=None, account="alice"):
    core.objects[address] = body if body is not None else payload(1)
    transfer = await submit(core, address, name, account=account)
    await settle(core, transfer.id)
    assert (await core.repository.get(transfer.id)).state == TransferState.COMPLETED
    artifact = (await core.repository.artifacts(transfer.id))[0]
    assert Path(artifact.target).read_bytes() == core.objects[address]
    return transfer, artifact


async def request_row(transfer_id):
    async with database.get_db() as connection:
        return await connection.fetchone(
            """SELECT state,equivalence_disposition,equivalence_reason,equivalence_target_artifact_id
               FROM transfer_requests WHERE transfer_id=? ORDER BY ordinal DESC LIMIT 1""", (transfer_id,))


async def consolidations(transfer_id):
    async with database.get_db() as connection:
        return await connection.fetchall(
            """SELECT c.torrent_id AS canonical_transfer_id,c.id AS canonical_artifact_id
               FROM artifact_consolidations a JOIN download_files c ON c.id=a.canonical_artifact_id
               WHERE a.source_transfer_id=?""", (transfer_id,))


def starts(core):
    return [call for call in core.executor.calls if call[0] == "start"]


# -- P1: incident-derived sequential success -----------------------------------

async def test_p1_equal_object_under_another_name_and_host_lands_on_completed_material(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    a, artifact = await completed(core, body=body)
    started = starts(core)
    mtime = os.stat(artifact.target).st_mtime_ns

    # Different host, name and request fingerprint; size unknown until sampled.
    core.objects["host-b.example/d/9zK"] = body
    b = await submit(core, "host-b.example/d/9zK", "unrelated-name.bin")
    await settle(core, b.id)

    assert (await core.repository.get(b.id)).state == TransferState.CONSOLIDATED
    assert await core.repository.executions(b.id) == ()
    assert starts(core) == started
    assert [(row["canonical_transfer_id"], row["canonical_artifact_id"]) for row in await consolidations(b.id)] == [
        (a.id, artifact.id)]
    row = await request_row(b.id)
    assert (row["state"], row["equivalence_disposition"]) == ("resolved", "recovered")
    assert row["equivalence_reason"] == "completed_material_reused:full_content_sample"
    # The incoming route was sampled once; the completed route was never asked
    # again (no refresh, no sample of its old address after completion).
    assert core.executor.sampled.count("host-b.example/d/9zK") == 1
    assert "host-a.example/f/7Qx" not in core.executor.sampled
    assert not [call for call in core.provider.calls if call[0] == "refresh"]
    # The original material and history are untouched.
    assert (await core.repository.get(a.id)).state == TransferState.COMPLETED
    assert Path(artifact.target).read_bytes() == body and os.stat(artifact.target).st_mtime_ns == mtime
    # Settled by completed material: the submitter's completion announcement.
    async with database.get_db() as connection:
        events = await connection.fetchall(
            "SELECT detail FROM application_events WHERE transfer_id=? AND kind='consolidated'", (b.id,))
    assert [event["detail"] for event in events] == [COMPLETED_MATERIAL_SETTLEMENT]


async def test_p1_local_material_signature_matches_the_independent_oracle(tmp_path, db):
    core = await build(tmp_path)
    body = payload(3)
    _a, artifact = await completed(core, body=body)
    current = (await core.repository.artifacts(_a.id))[0]
    sampled = await core.engine.material_fingerprint(current)
    fingerprint = sampled.fingerprint
    assert fingerprint.kind == FingerprintKind.FULL_CONTENT_SAMPLE
    stat = os.stat(artifact.target)
    assert sampled.identity == (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    assert (fingerprint.total_bytes, fingerprint.signature) == (len(body), oracle(body))
    assert artifact.id == current.id


async def test_p1_baseline_shape_differs_from_lineage_reuse(tmp_path, db):
    """Control: the unrelated request carries a random-like fingerprint, so the
    lineage path (``_frozen_satisfiable``) never sees the completed owner."""
    core = await build(tmp_path)
    a, artifact = await completed(core)
    core.objects["host-c.example/x"] = core.objects["host-a.example/f/7Qx"]
    b = await submit(core, "host-c.example/x", "other.bin")
    record = (await core.repository.requests(b.id))[0]
    assert artifact.id not in {item.id for item in await core.engine.canonical.equivalence_targets(record)}


async def _reused(tmp_path, address):
    core = await build(tmp_path)
    body = payload(1)
    a, artifact = await completed(core, body=body)
    core.objects[address] = body
    b = await submit(core, address, "copy.bin")
    await settle(core, b.id)
    assert (await core.repository.get(b.id)).state == TransferState.CONSOLIDATED
    return core, a, b, artifact, body


async def test_b4_deleting_the_consolidated_contributor_leaves_the_canonical_owner_whole(tmp_path, db):
    """Delete (provider copy included -- DownloadPulse has no act that deletes a
    completed payload; arr ``deleteFiles`` is never deletion authority) of the
    satisfied submission: its tombstone only. The canonical transfer, its
    file and its completion stand; nothing of it is reclaimed."""
    core, a, b, artifact, body = await _reused(tmp_path, "host-b.example/del1")
    await core.engine.delete(b.id, remote=True)
    await core.engine.tick()
    assert (await core.repository.get(b.id)).state == TransferState.DELETED
    assert (await core.repository.get(a.id)).state == TransferState.COMPLETED
    assert (await core.repository.artifacts(a.id))[0].state == "completed"
    assert Path(artifact.target).read_bytes() == body


async def test_b4_deleting_the_canonical_owner_while_the_association_stands(tmp_path, db):
    """Delete of the canonical transfer while the consolidated association
    remains: the act is fenced on ALL affected demand (the contributor's
    included -- authorized against the owner's own demand alone it is
    refused and changes nothing), the completed payload is retained, and the
    surviving contributor never claims completion through delivery: its
    fulfilment names an owner that is deleted (external delivery reports
    ``shared_transfer_failed``, ``external.service._deliverable``)."""
    from transfers._repository_base import DemandChanged

    core, a, b, artifact, body = await _reused(tmp_path, "host-b.example/del2")
    affected = await core.repository.outstanding_demand(a.id)
    assert {row["transfer_id"] for row in affected} == {a.id, b.id}
    own = {str(row["id"]) for row in affected if row["transfer_id"] == a.id}
    with pytest.raises(DemandChanged):
        await core.engine.delete(a.id, remote=True, expected_demand=own)
    assert (await core.repository.get(a.id)).state == TransferState.COMPLETED

    await core.engine.delete(a.id, remote=True, expected_demand={str(row["id"]) for row in affected})
    await core.engine.tick()
    assert (await core.repository.get(a.id)).state == TransferState.DELETED
    assert Path(artifact.target).read_bytes() == body
    served = await fulfilment(b.id, "consolidated")
    assert [(row["id"], row["owner_status"]) for row in served["foreign"]] == [(artifact.id, "deleted")]


# -- P2: negative controls, live comparison ------------------------------------

async def test_p2_same_size_different_bytes_is_a_recorded_contradiction(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    a, artifact = await completed(core, body=body)
    other = body[:-10] + bytes(10)  # differs only inside the last window
    core.objects["host-b.example/z"] = other
    b = await submit(core, "host-b.example/z", "Show.S01E01.mkv")  # same name, same size
    await settle(core, b.id)

    assert await consolidations(b.id) == []
    assert (await core.repository.get(b.id)).state == TransferState.COMPLETED
    assert len(await core.repository.executions(b.id)) == 1
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_contradicted:sample_mismatch"
    assert Path(artifact.target).read_bytes() == body


async def test_p2_prefix_only_proof_never_satisfies_completed_reuse(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    await completed(core, body=body)
    core.objects["host-b.example/p"] = body
    core.executor.no_ranges.add("host-b.example/p")
    b = await submit(core, "host-b.example/p", "Show.S01E01.mkv")
    await settle(core, b.id)

    assert await consolidations(b.id) == []
    assert len(await core.repository.executions(b.id)) == 1
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_unavailable:prefix_only"


async def test_p2_unavailable_proof_and_transient_route_fall_through_without_hold(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    await completed(core, body=body)
    # A provider-issued transient route is never probed for this optional proof.
    core.objects["issued/route"] = body
    core.provider.transient.add("issued/route")
    b = await submit(core, "issued/route", "x.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert "issued/route" not in core.executor.sampled
    row = await request_row(b.id)
    assert row["equivalence_reason"] == "completed_reuse_unavailable:transient_route"
    # Never held for the optional proof: the ordinary acquisition path owns it.
    assert row["equivalence_disposition"] not in {"exhausted", "unverified", "recovered"}
    assert (await core.repository.get(b.id)).state != TransferState.CONSOLIDATED
    # A durable route whose sample times out: unavailable, ordinary acquisition, no hold.
    core.objects["slow/route"] = body
    core.provider.sizes["slow/route"] = len(body)
    core.executor.unreadable.add("slow/route")
    c = await submit(core, "slow/route", "y.bin")
    await settle(core, c.id)
    assert await consolidations(c.id) == []
    assert (await request_row(c.id))["equivalence_reason"] == "completed_reuse_unavailable:timeout"
    assert (await core.repository.get(c.id)).state == TransferState.COMPLETED


async def test_p2_unknown_reported_size_without_any_completed_object_is_never_probed(tmp_path, db):
    core = await build(tmp_path)
    core.objects["host-q.example/1"] = payload(5)
    a = await submit(core, "host-q.example/1", "first.bin")
    await settle(core, a.id)
    assert (await core.repository.get(a.id)).state == TransferState.COMPLETED
    assert (await request_row(a.id))["equivalence_reason"] == "no_equivalence_target"
    assert "host-q.example/1" not in core.executor.sampled


async def test_p2_differently_named_standalone_objects_consolidate_against_a_live_owner(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    for address in ("live-a.example/1", "live-b.example/2"):
        core.objects[address] = body
        core.provider.sizes[address] = len(body)
    a = await submit(core, "live-a.example/1", "Episode.mkv")
    for _ in range(4):
        await core.engine.tick()
        if await core.repository.executions(a.id):
            break
    assert await core.repository.executions(a.id)
    b = await submit(core, "live-b.example/2", "renamed-copy.bin")
    for _ in range(4):
        await core.engine.tick()
    assert [row["canonical_transfer_id"] for row in await consolidations(b.id)] == [a.id]
    assert await core.repository.executions(b.id) == ()


def test_p2_collection_member_slots_stay_name_bound():
    def member(name, path, size=10):
        return TransferCandidate(name, (Endpoint("memory", f"m/{name}"),), expected_bytes=size, relative_path=path)

    def single(name, address, size=10):
        return TransferCandidate(name, (Endpoint("memory", address),), expected_bytes=size)

    for names_bind in (True, False):
        assert pairing_failure(member("a.bin", "set/a.bin"), member("b.bin", "set/b.bin"),
                               names_bind=names_bind) == "logical_pairing_mismatch"
        assert pairing_failure(single("a.bin", "x/1"), member("b.bin", "set/b.bin"),
                               names_bind=names_bind) == "logical_pairing_mismatch"
    # Names bind unless the cohort owner established they need not (another
    # transfer's standalone owner in scope); then a narrowing fact admits them.
    assert pairing_failure(single("a.bin", "x/1"), single("b.bin", "y/2")) == "logical_pairing_mismatch"
    assert pairing_failure(single("a.bin", "x/1"), single("b.bin", "y/2"), names_bind=False) == ""
    # An unknown size is decided by the bounded sample (durable routes only);
    # two known sizes that differ never pair.
    assert pairing_failure(single("a.bin", "x/1", 0), single("b.bin", "y/2"), names_bind=False) == ""
    transient = TransferCandidate("b.bin", (Endpoint("memory", "y/2", transient=True),), expected_bytes=0)
    assert pairing_failure(single("a.bin", "x/1", 0), transient, names_bind=False) == "logical_pairing_mismatch"
    assert pairing_failure(single("a.bin", "x/1", 9), single("b.bin", "y/2"), names_bind=False) == "logical_pairing_mismatch"


# -- P3: material validity ------------------------------------------------------

async def test_p3_externally_modified_material_is_not_the_proven_object(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    _a, artifact = await completed(core, body=body)
    Path(artifact.target).write_bytes(body[:-5] + b"XXXXX")  # same size, new content
    core.objects["host-b.example/m"] = body
    b = await submit(core, "host-b.example/m", "copy.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_contradicted:sample_mismatch"
    assert Path(artifact.target).read_bytes() == body[:-5] + b"XXXXX"


async def test_p3_symlinked_or_missing_material_is_never_read(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    a, artifact = await completed(core, body=body)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(body)
    Path(artifact.target).unlink()
    Path(artifact.target).symlink_to(outside)
    current = (await core.repository.artifacts(a.id))[0]
    assert await core.engine.material_fingerprint(current) is None
    core.objects["host-b.example/s"] = body
    b = await submit(core, "host-b.example/s", "copy.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    # R6: a potential target excluded for its material, distinct from "no target".
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_material_invalid"
    assert outside.read_bytes() == body


# -- P4: principal scope ---------------------------------------------------------

async def test_p4_another_accounts_completed_material_is_never_reused(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    await completed(core, body=body, account="alice")
    core.objects["host-b.example/o"] = body
    b = await submit(core, "host-b.example/o", "copy.bin", account="bob")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert len(await core.repository.executions(b.id)) == 1
    # Bob's request learned nothing about Alice's library: not even a probe.
    assert "host-b.example/o" not in core.executor.sampled
    assert (await request_row(b.id))["equivalence_reason"] == "no_equivalence_target"


# -- P5: completion/generation fences --------------------------------------------

class _ReplacingEngine(TransferEngine):
    """Replaces the completed payload right after it was proven, before landing."""
    replaced = False

    async def material_fingerprint(self, artifact):
        result = await super().material_fingerprint(artifact)
        if result is not None and not self.replaced:
            type(self).replaced = True
            body = Path(artifact.target).read_bytes()
            Path(artifact.target).write_bytes(bytes(len(body)))
        return result


class _RegeneratingEngine(TransferEngine):
    """Advances the completed artifact's material generation after the proof."""
    advanced = False

    async def material_fingerprint(self, artifact):
        result = await super().material_fingerprint(artifact)
        if result is not None and not self.advanced:
            type(self).advanced = True
            async with database.get_db() as connection:
                await connection.execute(
                    """INSERT INTO artifact_material_state(artifact_id,material_generation,destination)
                       VALUES(?,7,?) ON CONFLICT(artifact_id) DO UPDATE SET material_generation=material_generation+1""",
                    (artifact.id, artifact.target))
                await connection.commit()
        return result


class _SwappingEngine(TransferEngine):
    """After the FINAL sample (the one before landing), swaps in a new file of
    identical bytes: same signature, size and generation -- a different file."""
    calls = 0

    async def material_fingerprint(self, artifact):
        result = await super().material_fingerprint(artifact)
        type(self).calls += 1
        if result is not None and type(self).calls == 2:
            target = Path(artifact.target)
            twin = target.with_name(target.name + ".twin")
            twin.write_bytes(target.read_bytes())
            os.replace(twin, target)
        return result


@pytest.mark.parametrize("engine_class", [_ReplacingEngine, _RegeneratingEngine, _SwappingEngine])
async def test_p5_material_changed_between_proof_and_landing_is_never_attached(tmp_path, db, engine_class):
    engine_class.replaced = engine_class.advanced = False
    engine_class.calls = 0
    core = await build(tmp_path, engine_class)
    body = payload(1)
    await completed(core, body=body)
    core.objects["host-b.example/r"] = body
    b = await submit(core, "host-b.example/r", "copy.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_invalidated"
    assert (await core.repository.get(b.id)).state == TransferState.COMPLETED
    assert len(await core.repository.executions(b.id)) == 1


# -- B1: comparable strong digests decide before samples ---------------------------

async def test_b1_contradictory_comparable_digest_overrides_matching_samples(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    core.provider.digests["host-a.example/f/7Qx"] = (("sha256", hashlib.sha256(body).hexdigest()),)
    a, artifact = await completed(core, body=body)
    core.objects["host-b.example/i"] = body                      # identical bytes, size and windows
    core.provider.digests["host-b.example/i"] = (("sha256", "0" * 64),)
    b = await submit(core, "host-b.example/i", "copy.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_contradicted:integrity_mismatch"
    assert len(await core.repository.executions(b.id)) == 1
    # The one size-discovery sample of the incoming route was its only read:
    # the digest decided before any comparison, whatever the windows say.
    assert core.executor.sampled.count("host-b.example/i") == 1


async def test_b1_incomparable_digest_types_never_contradict(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    core.provider.digests["host-a.example/f/7Qx"] = (("sha256", hashlib.sha256(body).hexdigest()),)
    a, artifact = await completed(core, body=body)
    core.objects["host-b.example/j"] = body
    core.provider.digests["host-b.example/j"] = (("md5", "0" * 32), ("sha512", "f" * 128))
    b = await submit(core, "host-b.example/j", "copy.bin")
    await settle(core, b.id)
    assert [row["canonical_artifact_id"] for row in await consolidations(b.id)] == [artifact.id]


async def test_b1a_a_matching_digest_never_conceals_a_contradictory_one(tmp_path, db):
    """Completed-material reuse: SHA-256 agrees, SHA-512 contradicts, and the
    bounded samples and size match -- no equivalence; ordinary acquisition."""
    core = await build(tmp_path)
    body = payload(1)
    sha256, sha512 = hashlib.sha256(body).hexdigest(), hashlib.sha512(body).hexdigest()
    core.provider.digests["host-a.example/f/7Qx"] = (("sha256", sha256), ("sha512", sha512))
    _a, artifact = await completed(core, body=body)
    core.objects["host-b.example/mix"] = body
    core.provider.digests["host-b.example/mix"] = (("sha256", sha256), ("sha512", "0" * 128))
    b = await submit(core, "host-b.example/mix", "copy.bin")
    await settle(core, b.id)
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_contradicted:integrity_mismatch"
    assert len(await core.repository.executions(b.id)) == 1


def test_b1a_name_independent_pairs_are_vetoed_while_established_pairs_keep_their_precedence():
    def candidate(name, address, sha512):
        return TransferCandidate(name, (Endpoint("memory", address),), expected_bytes=10, integrity=(
            IntegrityMetadata("sha256", "a" * 64), IntegrityMetadata("sha512", sha512)))

    left = candidate("a.bin", "x/1", "1" * 128)
    # The newly eligible pair (admitted past its names): vetoed by SHA-512.
    vetoed = _presampling_evidence(left, candidate("b.bin", "y/2", "2" * 128), names_bind=False)
    assert vetoed.reason == "integrity_mismatch"
    # An established same-name pair: unchanged precedence.
    kept = _presampling_evidence(left, candidate("a.bin", "y/2", "2" * 128))
    assert kept.kind == "strong_integrity"


async def test_b2a_equal_known_sizes_never_admit_a_transient_route_past_its_name(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    core.provider.sizes["live-a.example/k"] = core.provider.sizes["issued/k"] = len(body)
    await _live(core, "live-a.example/k", "Episode.mkv", body)
    core.objects["issued/k"] = body
    core.provider.transient.add("issued/k")
    b = await submit(core, "issued/k", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert await consolidations(b.id) == []
    assert "issued/k" not in core.executor.sampled
    assert (await request_row(b.id))["equivalence_disposition"] not in {"exhausted", "unverified", "recovered"}

    def single(address, *, transient=False, digest=()):
        return TransferCandidate(address, (Endpoint("memory", address, transient=transient),), expected_bytes=10,
                                 integrity=tuple(IntegrityMetadata("sha256", item) for item in digest))

    assert pairing_failure(single("x/1"), single("y/2", transient=True), names_bind=False) == "logical_pairing_mismatch"
    # A shared strong digest still decides without reading any route.
    shared = single("y/2", transient=True, digest=("c" * 64,))
    assert pairing_failure(single("x/1", digest=("c" * 64,)), shared, names_bind=False) == ""
    assert _presampling_evidence(single("x/1", digest=("c" * 64,)), shared, names_bind=False).kind == "strong_integrity"


# -- D-1: one account only, even for a request another account joined -------------

async def test_d1_a_request_another_account_joined_is_never_settled_by_completed_material(tmp_path, db):
    """Audit D-1: Bob joins Alice's identical pending request before its reuse
    decision. One account's material never settles a request two accounts
    hold: no consolidation, no completed-material notice (no path), no demand
    of Bob's on Alice's object -- her control of it is unchanged -- and the
    request is acquired ordinarily."""
    core = await build(tmp_path)
    body = payload(1)
    a, artifact = await completed(core, body=body, account="alice")
    core.objects["host-b.example/j1"] = body
    pending = await submit(core, "host-b.example/j1", "copy.bin", account="alice")
    joined = await submit(core, "host-b.example/j1", "copy.bin", account="bob")
    assert joined.id == pending.id
    assert {row["account_id"] for row in await core.repository.outstanding_demand(pending.id)} == {"alice", "bob"}
    await settle(core, pending.id)
    assert await consolidations(pending.id) == []
    assert len(await core.repository.executions(pending.id)) == 1
    assert {row["transfer_id"] for row in await core.repository.outstanding_demand(a.id)} == {a.id}
    async with database.get_db() as connection:
        notices = await connection.fetchall(
            "SELECT detail FROM application_events WHERE transfer_id=? AND kind='consolidated'", (pending.id,))
    assert notices == []
    assert "host-b.example/j1" not in core.executor.sampled
    assert (await request_row(pending.id))["equivalence_reason"] == "no_equivalence_target"


async def test_d1_the_same_account_alone_is_still_settled(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    _a, artifact = await completed(core, body=body, account="alice")
    core.objects["host-b.example/j2"] = body
    own = await submit(core, "host-b.example/j2", "copy.bin", account="alice")
    await settle(core, own.id)
    assert [row["canonical_artifact_id"] for row in await consolidations(own.id)] == [artifact.id]


async def test_d1_a_live_owner_matched_past_its_name_is_refused_if_another_account_joins_before_attach(tmp_path, db):
    """Gate 9 review G9-D1R: Alice's renamed copy is proven equal to her own
    live download; between that proof and its attachment Bob joins the
    request. ``attach`` re-checks the one-account rule in its transaction and
    refuses; the joined request is then acquired ordinarily, never merged
    onto Alice's object, and Alice's object gains no demand of Bob's."""
    core = await build(tmp_path)
    body = payload(4)
    a = await _live(core, "live-a.example/r", "Episode.mkv", body)
    core.objects["live-b.example/r"] = body
    real_attach = core.engine.canonical.attach
    seen = []

    async def attach(primary, record, candidates, size, *, reuse=None, past_name=False):
        seen.append(past_name)
        if past_name and len(seen) == 1:
            joined = await submit(core, "live-b.example/r", "renamed.bin", account="bob")
            assert joined.id == record.transfer_id
        return await real_attach(primary, record, candidates, size, reuse=reuse, past_name=past_name)

    core.engine.canonical.attach = attach
    b = await submit(core, "live-b.example/r", "renamed.bin", account="alice")
    for _ in range(6):
        await core.engine.tick()
    assert seen[0] is True
    assert await consolidations(b.id) == []
    assert len(await core.repository.executions(b.id)) == 1
    assert {row["account_id"] for row in await core.repository.outstanding_demand(a.id)} == {"alice"}


async def _mixed_name_request(core, *, joiner=None):
    """Alice's live ``Episode.mkv``; then Alice's request whose FIRST source
    shares that name but cannot prove anything (its reads time out) and
    whose second source, renamed, proves by bounded sample. ``joiner`` joins
    the request between that proof and its attachment."""
    body = payload(5)
    a = await _live(core, "live-a.example/m", "Episode.mkv", body)
    core.objects["live-c.example/m"] = core.objects["live-b.example/m"] = body
    core.executor.unreadable.add("live-c.example/m")
    core.provider.names["live-c.example/m"] = "Episode.mkv"
    core.provider.mirrors["live-c.example/m"] = ("live-b.example/m",)
    real_attach = core.engine.canonical.attach
    seen = []

    async def attach(primary, record, candidates, size, *, reuse=None, past_name=False):
        seen.append(past_name)
        if joiner and past_name and len(seen) == 1:
            joined = await submit(core, "live-c.example/m", "renamed.bin", account=joiner)
            assert joined.id == record.transfer_id
        return await real_attach(primary, record, candidates, size, reuse=reuse, past_name=past_name)

    core.engine.canonical.attach = attach
    b = await submit(core, "live-c.example/m", "renamed.bin", account="alice")
    for _ in range(6):
        await core.engine.tick()
    resolved = await core.provider.resolve(TransferRequest("parcel", "live-c.example/m", name="renamed.bin"))
    assert [candidate.name for candidate in resolved.candidates] == ["Episode.mkv", "renamed.bin"]
    return a, b, seen


async def test_d1_mixed_name_sources_never_exempt_a_past_name_proof_from_the_one_account_recheck(tmp_path, db):
    """Gate 9 G9-D1R2: a same-named source that proved nothing does not make
    the attachment name-bound. The proof came from the renamed source, so the
    attachment re-checks the one-account rule in its transaction: Bob joined
    meanwhile, it is refused -- no merge onto Alice's object, no demand of
    Bob's on it, no completed-material notice."""
    core = await build(tmp_path)
    a, b, seen = await _mixed_name_request(core, joiner="bob")
    assert seen[0] is True
    assert await consolidations(b.id) == []
    assert {row["account_id"] for row in await core.repository.outstanding_demand(a.id)} == {"alice"}
    async with database.get_db() as connection:
        assert await connection.fetchall(
            "SELECT 1 FROM application_events WHERE transfer_id=? AND kind='consolidated'", (b.id,)) == []


async def test_d1_mixed_name_sources_of_one_account_still_consolidate_past_the_name(tmp_path, db):
    core = await build(tmp_path)
    a, b, seen = await _mixed_name_request(core)
    assert seen[0] is True
    assert [row["canonical_transfer_id"] for row in await consolidations(b.id)] == [a.id]
    assert await core.repository.executions(b.id) == ()


# -- D-2: every source's digests before any source proves --------------------------

async def test_d2_completed_reuse_one_matching_source_never_conceals_anothers_contradiction(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    sha = hashlib.sha256(body).hexdigest()
    core.provider.digests["host-a.example/f/7Qx"] = (("sha256", sha),)
    _a, artifact = await completed(core, body=body)
    core.provider.mirrors["host-b.example/m1"] = ("host-c.example/m2",)
    for address, digest in (("host-b.example/m1", sha), ("host-c.example/m2", "0" * 64)):
        core.objects[address] = body                       # identical bytes and windows everywhere
        core.provider.digests[address] = (("sha256", digest),)
    b = await submit(core, "host-b.example/m1", "copy.bin")
    await settle(core, b.id)
    assert len((await core.repository.artifacts(b.id))[0].candidates) == 2
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "completed_reuse_contradicted:integrity_mismatch"
    assert len(await core.repository.executions(b.id)) == 1


async def test_d2_live_owner_one_matching_source_never_conceals_anothers_contradiction(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    sha = hashlib.sha256(body).hexdigest()
    core.provider.digests["live-a.example/d"] = (("sha256", sha),)
    await _live(core, "live-a.example/d", "Episode.mkv", body)
    core.provider.mirrors["live-b.example/d1"] = ("live-c.example/d2",)
    for address, digest in (("live-b.example/d1", sha), ("live-c.example/d2", "0" * 64)):
        core.objects[address] = body
        core.provider.digests[address] = (("sha256", digest),)
    b = await submit(core, "live-b.example/d1", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert await consolidations(b.id) == []
    assert (await request_row(b.id))["equivalence_reason"] == "integrity_mismatch"
    assert len(await core.repository.executions(b.id)) == 1


# -- B2: unknown-size live owners under other names --------------------------------

async def _live(core, address, name, body):
    core.objects[address] = body
    transfer = await submit(core, address, name)
    for _ in range(4):
        await core.engine.tick()
        if await core.repository.executions(transfer.id):
            return transfer
    raise AssertionError("owner never started")


async def test_b2_unknown_size_differently_named_live_owner_is_proven_by_the_bounded_sample(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    a = await _live(core, "live-a.example/u", "Episode.mkv", body)   # sizes unknown on both sides
    core.objects["live-b.example/u"] = body
    b = await submit(core, "live-b.example/u", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert [row["canonical_transfer_id"] for row in await consolidations(b.id)] == [a.id]
    assert await core.repository.executions(b.id) == ()
    assert core.executor.sampled.count("live-b.example/u") == 1


async def test_b2_unknown_size_never_probes_a_transient_route_and_falls_back(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    await _live(core, "live-a.example/t", "Episode.mkv", body)
    core.objects["issued/t"] = body
    core.provider.transient.add("issued/t")
    b = await submit(core, "issued/t", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert await consolidations(b.id) == []
    assert "issued/t" not in core.executor.sampled
    row = await request_row(b.id)
    assert row["equivalence_disposition"] not in {"exhausted", "unverified", "recovered"}


async def test_b2_unproven_name_independent_comparison_is_traced_and_never_held(tmp_path, db):
    core = await build(tmp_path)
    body = payload(2)
    await _live(core, "live-a.example/p", "Episode.mkv", body)
    core.objects["live-b.example/p"] = body
    core.executor.no_ranges.add("live-b.example/p")                # prefix only
    b = await submit(core, "live-b.example/p", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert await consolidations(b.id) == []
    row = await request_row(b.id)
    assert (row["equivalence_disposition"], row["equivalence_reason"]) == ("independent", "name_independent_unproven")
    assert len(await core.repository.executions(b.id)) == 1


# -- B3: the live owner completes between proof and attachment ---------------------

async def test_b3_owner_completing_before_attachment_still_consolidates_without_a_second_writer(tmp_path, db):
    core = await build(tmp_path)
    body = payload(4)
    a = await _live(core, "live-a.example/c", "Episode.mkv", body)
    core.objects["live-b.example/c"] = body
    real_attach = core.engine.canonical.attach
    calls = []

    async def attach(primary, record, candidates, size, *, reuse=None, past_name=False):
        calls.append(reuse is None)
        if reuse is None and len(calls) == 1:
            # The proof against the LIVE owner is done; its acquisition now
            # completes before this attachment lands (deterministic interleave).
            for attempt in await core.repository.executions(a.id):
                core.executor.finish(attempt.handle)
            await core.engine.reconcile_executions()
            assert (await core.repository.get(a.id)).state == TransferState.COMPLETED
        return await real_attach(primary, record, candidates, size, reuse=reuse, past_name=past_name)

    core.engine.canonical.attach = attach
    b = await submit(core, "live-b.example/c", "renamed.bin")
    for _ in range(4):
        await core.engine.tick()
    assert calls[:2] == [True, False]                               # live attach refused, then completed landing
    artifact = (await core.repository.artifacts(a.id))[0]
    assert [row["canonical_artifact_id"] for row in await consolidations(b.id)] == [artifact.id]
    assert (await core.repository.get(b.id)).state == TransferState.CONSOLIDATED
    assert await core.repository.executions(b.id) == ()
    assert len(await core.repository.executions(a.id)) == 1
    assert (await request_row(b.id))["equivalence_reason"] == "completed_material_reused:full_content_sample"
    assert Path(artifact.target).read_bytes() == body


# -- AC-04.3: notification and default ordering -----------------------------------

async def test_completed_material_settlement_notifies_only_the_submitter_once(tmp_path, db, monkeypatch):
    core = await build(tmp_path)
    body = payload(1)
    a, _artifact = await completed(core, body=body)
    core.objects["host-b.example/n"] = body
    b = await submit(core, "host-b.example/n", "copy.bin")
    await settle(core, b.id)

    sent, seen_rows = [], []

    class Client:
        async def send_complete(self, name, **facts):
            sent.append((name, facts))

        async def send_extract_complete(self, *args, **kwargs):
            sent.append(("extract", kwargs))

    async def recipients(rows):
        seen_rows.extend(rows)
        return [("alice", account_notifications.AccountNotificationSettings())]

    monkeypatch.setattr(account_notifications, "recipients", recipients)
    monkeypatch.setattr(account_notifications, "client", lambda settings: Client())
    observability = Observability(core.repository)
    owner_item = await core.repository.presentation(a.id, details=True)
    await observability._deliver_personal(
        "consolidated", await core.repository.presentation(b.id, details=True),
        {"transfer_id": b.id, "detail": COMPLETED_MATERIAL_SETTLEMENT}, "copy.bin")
    assert [name for name, _facts in sent] == ["copy.bin"]
    assert sent[0][1]["size_bytes"] == owner_item["size_bytes"] == len(body)
    assert {row["transfer_id"] for row in seen_rows} == {b.id}
    # An ordinary consolidation (no detail) announces nothing personally.
    sent.clear()
    await observability._deliver_personal("consolidated", owner_item, {"transfer_id": b.id, "detail": None}, "x")
    assert sent == []


async def test_default_order_brings_the_satisfying_completed_transfer_to_the_top(tmp_path, db):
    core = await build(tmp_path)
    body = payload(1)
    a, _artifact = await completed(core, body=body)
    c, _other = await completed(core, address="host-c.example/c", name="later.bin", body=payload(9))
    async with database.get_db() as connection:
        await connection.execute("UPDATE torrents SET completed_at='2026-01-01 00:00:00' WHERE id=?", (a.id,))
        await connection.execute("UPDATE torrents SET completed_at='2026-01-02 00:00:00' WHERE id=?", (c.id,))
        await connection.commit()

    async def order(mode="queue"):
        page = await downloads_page(core.repository, status=None, plan=None, limit=50, offset=0, order=mode,
                                    disabled_provider_ids=frozenset(), routes_judged=False)
        return [int(row["id"]) for row in page["rows"]]

    assert (await order())[:2] == [c.id, a.id]
    core.objects["host-b.example/t"] = body
    b = await submit(core, "host-b.example/t", "copy.bin")
    await settle(core, b.id)
    assert (await core.repository.get(b.id)).state == TransferState.CONSOLIDATED
    assert (await order())[:2] == [a.id, c.id]
    # Explicit newest ordering stays admission order, untouched by reuse.
    assert await order("newest") == [c.id, a.id]
    async with database.get_db() as connection:
        row = await connection.fetchone("SELECT completed_at FROM torrents WHERE id=?", (a.id,))
    assert row["completed_at"] == "2026-01-01 00:00:00"
