"""AUDIT-1.0.18 R1-2: AllDebrid and Premiumize names and sizes are metadata,
never resolver-attested identity (the C1/C3 rule, applied to the other two
debrid adapters).

Every path that built a candidate from a provider-reported name and size --
AllDebrid's immediate unlock, delayed member, refresh re-issue and refresh
preparation; Premiumize's cloud and immediate members -- keeps them as the
candidate's name and ``expected_bytes`` and states no
``ResolverArtifactIdentityEvidence``. AllDebrid's early identification, which
could only have stated such evidence, is removed (no IDENTIFICATION
capability, no ``identify``). Two links of equal name and
reported size are one file only when core's content evidence says so: different
bytes stay separate, equal bytes still converge by sampling.

Real providers, engine and equivalence owner; only the providers' HTTP and the
executor are fakes. No network, no live provider.
"""
from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock

import pytest

import db.database as database
import test_alldebrid_delayed_generation as G
import test_early_source_identification as E
from test_audit_1018_r1_1_member_provenance import run, world
from test_v113_debridlink_engine import Sampler, drive
from test_v113_premiumize_provider import API, ok, provider_with
from integrations.runtime_state import ProviderRuntimeStateStore
from providers.alldebrid.host_runtime import AllDebridHostMaintenance
from providers.alldebrid.provider import AllDebridProvider
from providers.alldebrid.translation import delayed_resource
from transfers.convergence_engine import TransferEngine
from transfers.mirrors import EvidenceKind, shared_evidence
from transfers.models import (
    ArtifactFingerprint, Capability, Endpoint, ResourceState, TransferCandidate, TransferRequest, TransferState,
)
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

pytestmark = pytest.mark.asyncio

no_in_call_wait = G.no_in_call_wait
NAME, SIZE = "movie.bin", 4
HERE, THERE = E.link(E.HOSTS[0], "f/movie.bin"), E.link(E.HOSTS[1], "g/movie.bin")


def unlocking(**answer):
    client = AsyncMock()
    client.unlock_link.return_value = {"link": "https://dl.example.org/f", "filename": NAME, "filesize": SIZE,
                                       **answer}
    return client


def no_identity(candidate, size=SIZE):
    assert candidate.resolver_identity_evidence is None
    assert (candidate.name, candidate.expected_bytes) == (NAME, size)      # still the metadata


# -- AllDebrid: every path that reads a name and a size ---------------------------------

async def test_alldebrid_an_immediate_unlock_reports_metadata_never_identity():
    (candidate,) = (await AllDebridProvider(client=unlocking()).resolve(TransferRequest("https", HERE))).candidates
    no_identity(candidate)


async def test_alldebrid_a_refresh_reissue_reports_metadata_never_identity():
    provider = AllDebridProvider(client=unlocking())
    stored = TransferCandidate(NAME, (Endpoint("https", "", transient=True),), SIZE, provider_id="alldebrid",
                               refresh_request=TransferRequest("https", HERE, NAME))
    (candidate,) = (await provider.refresh(stored)).candidates
    no_identity(candidate)


async def test_alldebrid_a_refresh_preparations_generated_link_reports_metadata_never_identity():
    client = AsyncMock()
    client.delayed_link.return_value = {"status": 2, "link": "https://dl.example.org/gen", "filename": NAME,
                                        "filesize": SIZE}
    provider = AllDebridProvider(client=client)
    stored = TransferCandidate(NAME, (Endpoint("https", "", transient=True),), SIZE, provider_id="alldebrid",
                               refresh_request=TransferRequest("https", HERE, NAME))
    result = await provider.refresh_prepared(stored, delayed_resource("job-1", HERE, deadline=10**12,
                                                                      name=NAME, size=SIZE))
    assert result.state == ResourceState.AVAILABLE
    no_identity(result.candidates[0])


class NamedGenerations(G.Generations):
    """``link/delayed`` answering a file name and size with the link, as a
    generated-link answer may."""

    async def _post(self, version, endpoint, data):
        answer = await super()._post(version, endpoint, data)
        if endpoint == "link/delayed" and answer.get("status") == 2:
            name, size = self.files[data["id"].removeprefix("job-").split("~")[0]]
            answer = {**answer, "filename": name, "filesize": size}
        return answer


async def test_alldebrid_a_delayed_member_reports_metadata_never_identity(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "r12-delayed.sqlite3", client=NamedGenerations())
    url = G.delayed(w, E.HOSTS[0], "d", NAME, SIZE)
    transfer = await E.submit(w.engine, url)
    await G.resolve(w)
    w.client.ready.add(url)
    await run(w, passes=4)
    (artifact,) = await w.repository.artifacts(transfer.id)
    selected = artifact.candidates[artifact.selected]
    assert selected.endpoints[0].address.endswith(f"/gen/{NAME}")
    # The artifact's candidate is named by core's placement; the reported size stays its metadata.
    assert selected.resolver_identity_evidence is None and selected.expected_bytes == SIZE


async def test_alldebrid_states_no_early_identification():
    provider = AllDebridProvider(client=AsyncMock())
    assert Capability.IDENTIFICATION not in provider.descriptor.capabilities
    assert not hasattr(provider, "identify")


# -- Premiumize: its one candidate builder, for both member forms ----------------------

async def test_premiumize_a_cloud_member_reports_metadata_never_identity():
    provider, _transport = provider_with({("GET", "item/details"): [
        ok(id="f1", name=NAME, size=SIZE, link="https://cdn.premiumize.example/fresh")]})
    member = TransferRequest("https", f"{API}/item/details?id=f1", NAME, preferred_provider="premiumize")
    (candidate,) = (await provider.resolve(member)).candidates
    no_identity(candidate)


async def test_premiumize_an_immediate_member_reports_metadata_never_identity():
    provider, _transport = provider_with({("POST", "transfer/directdl"): [
        ok(content=[{"path": NAME, "size": SIZE, "link": "https://cdn.premiumize.example/m"}])]})
    member = TransferRequest("https", f"{API}/transfer/directdl?src=https%3A%2F%2Frapid.example%2Ff&path={NAME}"
                             f"&size={SIZE}", NAME, preferred_provider="premiumize")
    (candidate,) = (await provider.resolve(member)).candidates
    no_identity(candidate)


# -- the equivalence owner: equal name and size prove nothing --------------------------

class Bytes:
    """An executor that samples what each address serves."""

    def __init__(self, bodies):
        self.bodies = bodies

    def executor_for_subject(self, subject):
        return self

    async def fingerprint(self, subject):
        body = self.bodies[subject.candidate.endpoints[0].address]
        return ArtifactFingerprint(len(body), hashlib.sha256(body).hexdigest())


async def test_two_alldebrid_links_of_equal_name_and_size_are_not_proven_one_file():
    left = (await AllDebridProvider(client=unlocking(link="https://dl.example.org/a")).resolve(
        TransferRequest("https", HERE))).candidates[0]
    right = (await AllDebridProvider(client=unlocking(link="https://dl.example.org/b")).resolve(
        TransferRequest("https", THERE))).candidates[0]
    evidence = await shared_evidence(left, right, Bytes({"https://dl.example.org/a": b"AAAA",
                                                         "https://dl.example.org/b": b"BBBB"}))
    assert evidence.kind != EvidenceKind.RESOLVER_ATTESTED and not evidence.proves_individual


async def test_two_premiumize_members_of_equal_name_and_size_are_not_proven_one_file():
    async def member(host, link):
        provider, _transport = provider_with({("POST", "transfer/directdl"): [
            ok(content=[{"path": NAME, "size": SIZE, "link": link}])]})
        request = TransferRequest("https", f"{API}/transfer/directdl?src=https%3A%2F%2F{host}%2Ff&path={NAME}"
                                  f"&size={SIZE}", NAME, preferred_provider="premiumize")
        return (await provider.resolve(request)).candidates[0]
    left = await member("rapid.example", "https://cdn.premiumize.example/1")
    right = await member("other.example", "https://cdn.premiumize.example/2")
    assert left.source_identity != right.source_identity            # independent sources
    evidence = await shared_evidence(left, right, Bytes({"https://cdn.premiumize.example/1": b"AAAA",
                                                         "https://cdn.premiumize.example/2": b"BBBB"}))
    assert evidence.kind != EvidenceKind.RESOLVER_ATTESTED and not evidence.proves_individual


# -- the real engine: separate unless the content says otherwise -----------------------

class Links(E.Hosters):
    """AllDebrid hoster links whose generated link names its source."""

    async def unlock_link(self, link):
        self.unlocks.append(link)
        name, size = self.files[link]
        return {"link": f"https://dl.example.org/{link.split('://', 1)[1]}", "filename": name, "filesize": size}


class Served(Sampler):
    def _body(self, address):
        return self.bodies[address.split("://", 1)[1]]


async def two_links(tmp_path, monkeypatch, here_body, there_body):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "r12-engine.sqlite3")
    await database.init_db()
    client = Links()
    client.files.update({HERE: (NAME, SIZE), THERE: (NAME, SIZE)})
    repository, registry = TransferRepository(), IntegrationRegistry()
    alldebrid = AllDebridProvider(client=client)
    registry.register_provider(alldebrid)
    executor = Served(repository.authorize_execution, {f"dl.example.org/{HERE.split('://', 1)[1]}": here_body,
                                                       f"dl.example.org/{THERE.split('://', 1)[1]}": there_body})
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "downloads"),
                            policy=TransferPolicy(retry_delay=0, adoption_stability_seconds=0,
                                                  max_active_executions=8, resolution_concurrency=8),
                            clock=lambda: 1000.0)
    await engine.initialize()
    store = ProviderRuntimeStateStore()
    await store.start()
    maintenance = AllDebridHostMaintenance(store, clock=E.Clock())
    maintenance.bind(alldebrid, initial=True)
    await maintenance.start()
    await maintenance.maintain()
    transfer = await engine.submit((TransferRequest("https", HERE, NAME), TransferRequest("https", THERE, NAME)),
                                   name="movie", deduplicate=False)
    await drive(engine, executor, repository, transfer.id, cycles=12)
    return repository, executor, transfer


async def test_alldebrid_links_of_equal_name_and_size_serving_different_bytes_stay_separate(tmp_path, monkeypatch):
    repository, executor, transfer = await two_links(tmp_path, monkeypatch, b"AAAA", b"BBBB")
    assert (await repository.get(transfer.id)).state == TransferState.COMPLETED
    artifacts = await repository.artifacts(transfer.id)
    assert len(artifacts) == 2 and all(len(artifact.candidates) == 1 for artifact in artifacts)
    assert len(executor.fetched) == 2


async def test_alldebrid_links_serving_equal_bytes_still_converge_by_sampling(tmp_path, monkeypatch):
    repository, executor, transfer = await two_links(tmp_path, monkeypatch, b"same", b"same")
    assert (await repository.get(transfer.id)).state == TransferState.COMPLETED
    (artifact,) = await repository.artifacts(transfer.id)
    assert sorted(candidate.source_identity.key for candidate in artifact.candidates) == sorted(E.HOSTS)
    assert len(executor.fetched) == 1
