"""DP 1.0.17 objective E: early source identification (operator decision, Option A).

A provider that declares ``Capability.IDENTIFICATION`` states a hoster link's
identity (its name and exact byte size) without preparing it. Core asks only the
provider routing chose, only in a request's first route attempt, and:

* an existing canonical owner the equivalence owner proves equal takes the
  identified source as an alternate -- no unlock, no execution slot, the healthy
  writer untouched -- and the alternate is prepared only when it is used;
* otherwise the request returns, uncharged, to the ordinary resolution of the
  same route, whose unlock, refusals, fallback and budgets are exactly today's;
* an identification that is unavailable or incomplete is no answer at all.

Real engine, repository, cohort owner and AllDebrid provider; only AllDebrid's
HTTP client and the executor are fakes. No provider is called.

AUDIT-1.0.18 R1-2: AllDebrid itself no longer declares identification or states
resolver-attested identity (a reported name and size prove no two links one
file). Core's identification orchestration is provider-neutral and unchanged,
so it is exercised here through ``Attesting``: a test-boundary provider that
states, as an identifying provider may, the resolver-attested identity the
audited AllDebrid adapter used to state -- exactly as C1's ``AttestedDebridLink``
keeps ``test_quota_scope_holds``' consolidated-source cases.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

import db.database as database
from db.database import get_db
from fake_integrations import MemoryExecutor
from integrations.runtime_state import ProviderRuntimeStateStore
from providers.alldebrid.client import AllDebridAPIError
from providers.alldebrid.host_runtime import AllDebridHostMaintenance
from providers.alldebrid.provider import AllDebridProvider
from providers.general_http.provider import GeneralHttpProvider
from transfers.cohorts import _disposition
from transfers.convergence_engine import TransferEngine
from transfers.errors import Category, Domain, NormalizedError, Retryability, Stage
from transfers.models import (
    Capability, DeliveryKind, Endpoint, ExecutionObservation, ExecutionState, ResolverArtifactIdentityEvidence,
    SourceIdentity, TransferCandidate, TransferProgress, TransferRequest, TransferState,
)
from providers.alldebrid.client import parse_delayed_address
from urllib.parse import urlsplit
from transfers.policy import TransferPolicy
from transfers.registry import IntegrationRegistry
from transfers.recovery_repository import TransferRepository

pytestmark = pytest.mark.asyncio

HOSTS = ("onefichier.test", "rapidgator.test")
ARCHIVE = ("archive.part1.rar", 734_003_200)
OTHER = ("other.part1.rar", 524_288_000)


def native_hosts():
    return {"hosts": {"hosters": {
        "name": "hosters", "type": "premium", "domains": list(HOSTS),
        "regexps": [rf"https?://{host.replace('.', chr(92) + '.')}/.+" for host in HOSTS],
        "status": True, "quota": 10, "quotaMax": 100, "quotaType": "traffic", "limitSimuDl": 2}}}


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class Hosters:
    """AllDebrid's HTTP surface for hoster links, as its documentation states it:
    ``link/infos`` (identity, read only) and ``link/unlock`` (preparation)."""

    def __init__(self):
        self.files = {}            # link -> (filename, size)
        self.refused = {}          # link -> native unlock refusal code
        self.infos_answer = {}     # link -> replacement link/infos item, or an exception
        self.infos, self.unlocks = [], []

    async def get_user_hosts(self):
        return native_hosts()

    async def link_infos(self, link):
        self.infos.append(link)
        answer = self.infos_answer.get(link)
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        name, size = self.files[link]
        return {"link": link, "filename": name, "size": size, "host": "h", "hostDomain": "h.test"}

    async def unlock_link(self, link):
        self.unlocks.append(link)
        if link in self.refused:
            raise AllDebridAPIError(self.refused[link], "refused")
        name, size = self.files[link]
        return {"link": f"https://dl.example.org/{len(self.unlocks)}/{name}", "filename": name, "filesize": size}


class HttpExecutor(MemoryExecutor):
    descriptor = replace(MemoryExecutor.descriptor, id="e-http-memory", name="E deterministic HTTP executor")
    claim_schemes = frozenset({"http", "https"})


class Attesting(AllDebridProvider):
    """A test-boundary identifying provider: AllDebrid's resolution plus the
    identification and resolver-attested identity the audited adapter stated
    (``link/infos`` name and size; the unlock's name and size). It exists only
    to drive core's provider-neutral identification orchestration; the real
    AllDebrid adapter states neither (AUDIT-1.0.18 R1-2)."""

    def __init__(self, client):
        super().__init__(client=client)
        self.descriptor = replace(self.descriptor,
                                  capabilities=self.descriptor.capabilities | {Capability.IDENTIFICATION})

    def identifies(self, request):
        return (request.kind in {"http", "https"} and request.kind in self.descriptor.request_types
                and parse_delayed_address(request.payload) is None)

    async def identify(self, request):
        if not self.identifies(request):
            return None
        try:
            native = await self.client.link_infos(str(request.payload))
        except Exception:
            return None
        if not isinstance(native, dict) or native.get("error"):
            return None
        name, size = native.get("filename"), native.get("size")
        if (not isinstance(name, str) or not name.strip()
                or not isinstance(size, int) or isinstance(size, bool) or size <= 0):
            return None
        return TransferCandidate(
            name, (Endpoint("https", "", transient=True),), size, provider_id=self.descriptor.id,
            refresh_request=request,
            source_identity=SourceIdentity("host", str(urlsplit(str(request.payload)).hostname or "")
                                           .casefold().removeprefix("www.").rstrip(".")),
            resolver_identity_evidence=ResolverArtifactIdentityEvidence(resolved_name=name, exact_bytes=size),
            delivery=DeliveryKind.PROVIDER_ISSUED)

    def _unlocked(self, request, link, native):
        candidate = super()._unlocked(request, link, native)
        name = native.get("filename") or native.get("name")
        if name and candidate.expected_bytes > 0:
            candidate = replace(candidate, resolver_identity_evidence=ResolverArtifactIdentityEvidence(
                resolved_name=str(name), exact_bytes=candidate.expected_bytes))
        return candidate


async def build(tmp_path, monkeypatch, name, *, client=None, identifying=True, db=True):
    if db:
        monkeypatch.setattr(database, "DB_PATH", tmp_path / name)
        await database.init_db()
    client = client or Hosters()
    repository = TransferRepository()
    registry = IntegrationRegistry()
    alldebrid = Attesting(client) if identifying else AllDebridProvider(client=client)
    executor = HttpExecutor(repository.authorize_execution)
    registry.register_provider(alldebrid)
    registry.register_provider(GeneralHttpProvider())
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "downloads"),
                            policy=TransferPolicy(max_active_executions=1))
    await engine.initialize()
    store = ProviderRuntimeStateStore()
    await store.start()
    maintenance = AllDebridHostMaintenance(store, clock=Clock())
    maintenance.bind(alldebrid, initial=True)
    await maintenance.start()
    await maintenance.maintain()          # the host inventory routing reads
    return client, repository, engine, executor


def link(host, path):
    return f"https://{host}/{path}"


async def submit(engine, url):
    return await engine.submit((TransferRequest("https", url, url.rsplit("/", 1)[-1]),),
                               name=url.rsplit("/", 1)[-1], deduplicate=False)


async def ticks(engine, count=4):
    for _ in range(count):
        await engine.tick()


async def only_request(repository, transfer_id):
    (record,) = await repository.requests(transfer_id)
    return record


async def routes(request_id):
    """(provider, durable outcome, transition_kind) of every route attempt, in order."""
    async with get_db() as db:
        rows = await db.fetchall(
            """SELECT a.provider_id,p.outcome,p.transition_kind FROM route_attempt_provenance p
               JOIN resolution_attempts a ON a.id=p.resolution_attempt_id WHERE p.request_id=? ORDER BY p.ordinal""",
            (request_id,))
    return [(row["provider_id"], row["outcome"], row["transition_kind"]) for row in rows]


async def running_owner(tmp_path, monkeypatch, name, **kwargs):
    """A 1fichier archive being written by the one execution slot."""
    client, repository, engine, executor = await build(tmp_path, monkeypatch, name, **kwargs)
    owner_link = link(HOSTS[0], "a")
    client.files[owner_link] = ARCHIVE
    owner = await submit(engine, owner_link)
    await ticks(engine)
    (artifact,) = await repository.artifacts(owner.id)
    assert artifact.execution is not None and executor.jobs[artifact.execution.attempt_id].state == ExecutionState.RUNNING
    return client, repository, engine, executor, owner, artifact


async def test_an_identified_mirror_joins_the_running_owner_with_every_slot_full_and_unprepared(tmp_path, monkeypatch):
    client, repository, engine, executor, owner, artifact = await running_owner(tmp_path, monkeypatch, "join.sqlite3")
    writer = artifact.execution.attempt_id
    # The incident: the account refuses any further download of the mirror's host.
    mirror_link = link(HOSTS[1], "a")
    client.files[mirror_link] = ARCHIVE
    client.refused[mirror_link] = "LINK_TOO_MANY_DOWNLOADS"
    mirror = await submit(engine, mirror_link)
    await ticks(engine, 2)

    record = await only_request(repository, mirror.id)
    assert record.state == "resolved" and await _disposition(record.id) == "recovered"
    assert (await repository.get(mirror.id)).state == TransferState.CONSOLIDATED
    assert client.infos.count(mirror_link) == 1 and mirror_link not in client.unlocks
    assert await routes(record.id) == [("alldebrid", "identified", None)]
    (current,) = await repository.artifacts(owner.id)
    assert [candidate.source_identity.key for candidate in current.candidates] == list(HOSTS)
    joined = current.candidates[1]
    assert all(endpoint.transient and not endpoint.address for endpoint in joined.endpoints)
    # The healthy writer is untouched: same attempt, still running, one slot.
    assert current.execution.attempt_id == writer and current.selected == 0
    assert executor.jobs[writer].state == ExecutionState.RUNNING

    # The retained alternate is usable: the owner's source dies and recovery
    # prepares the mirror then -- through its own route's ordinary refresh.
    client.refused.pop(mirror_link)
    executor.jobs[writer] = ExecutionObservation(
        executor.jobs[writer].handle, ExecutionState.FAILED, TransferProgress(4, 1, 0),
        NormalizedError(Domain.NETWORK, Category.SOURCE_NOT_FOUND, Stage.EXECUTION, Retryability.NEVER))
    await ticks(engine)
    (recovered,) = await repository.artifacts(owner.id)
    assert recovered.selected == 1 and recovered.execution is not None
    assert recovered.execution.attempt_id != writer
    assert client.unlocks.count(mirror_link) == 1
    assert executor._addresses[recovered.execution.attempt_id].startswith("https://dl.example.org/")


async def test_an_unmatched_identification_is_prepared_by_the_same_route_and_charged_nothing(tmp_path, monkeypatch):
    client, repository, engine, executor, owner, _artifact = await running_owner(tmp_path, monkeypatch, "unmatched.sqlite3")
    other_link = link(HOSTS[1], "b")
    client.files[other_link] = OTHER
    other = await submit(engine, other_link)
    await ticks(engine)
    record = await only_request(repository, other.id)
    assert await routes(record.id) == [("alldebrid", "identified", None), ("alldebrid", "resolved", None)]
    assert client.infos.count(other_link) == 1 and client.unlocks.count(other_link) == 1
    assert record.attempts == 1 and record.error is None            # one preparation, as today
    (own,) = await repository.artifacts(other.id)
    assert own.candidates[0].name == OTHER[0] and own.execution is None      # queued behind the full slot


@pytest.mark.parametrize("code", ["LINK_TOO_MANY_DOWNLOADS", "MUST_BE_PREMIUM"])
async def test_an_unmatched_source_keeps_todays_refusal_waiting_and_fallback(tmp_path, monkeypatch, code):
    """The same refusal with and without identification: the request ends in the
    same state, with the same error, attempts, routes and artifacts."""
    outcomes = []
    for identifying in (True, False):
        client, repository, engine, _executor, _owner, _artifact = await running_owner(
            tmp_path, monkeypatch, f"refusal-{code}-{identifying}.sqlite3", identifying=identifying)
        other_link = link(HOSTS[1], "b")
        client.files[other_link] = OTHER
        client.refused[other_link] = code
        other = await submit(engine, other_link)
        await ticks(engine)
        record = await only_request(repository, other.id)
        outcomes.append((record.state, record.error.category if record.error else None, record.attempts,
                         [route for route in await routes(record.id) if route[1] != "identified"],
                         len(await repository.artifacts(other.id))))
        assert ("alldebrid", "identified", None) in await routes(record.id) if identifying else True
    assert outcomes[0] == outcomes[1], outcomes


@pytest.mark.parametrize("answer", [
    {"link": "x", "error": {"code": "LINK_DOWN", "message": "down"}},
    {"link": "x", "filename": ARCHIVE[0], "size": 0},
    {"link": "x", "size": ARCHIVE[1]},
    {"link": "x", "filename": ARCHIVE[0], "size": "734003200"},
    AllDebridAPIError("AUTH_BLOCKED", "blocked"),
    RuntimeError("network"),
])
async def test_unavailable_or_incomplete_identification_is_no_answer(tmp_path, monkeypatch, answer):
    client, repository, engine, _executor, owner, _artifact = await running_owner(tmp_path, monkeypatch, "none.sqlite3")
    mirror_link = link(HOSTS[1], "a")
    client.files[mirror_link] = ARCHIVE
    client.infos_answer[mirror_link] = answer
    mirror = await submit(engine, mirror_link)
    await ticks(engine)
    record = await only_request(repository, mirror.id)
    # Ordinary resolution, unchanged: one route, prepared, decided as today.
    assert await routes(record.id) == [("alldebrid", "resolved", None)]
    assert client.unlocks.count(mirror_link) == 1 and record.attempts == 1


@pytest.mark.parametrize("mirror_host,identity", [
    (HOSTS[1], (ARCHIVE[0], ARCHIVE[1] + 1)),           # contradictory size
    (HOSTS[1], ("archive.part2.rar", ARCHIVE[1])),      # another name
    (HOSTS[0], ARCHIVE),                                # the same source: never independent corroboration
])
async def test_identity_that_does_not_prove_equivalence_never_joins(tmp_path, monkeypatch, mirror_host, identity):
    client, repository, engine, _executor, owner, _artifact = await running_owner(tmp_path, monkeypatch, "neg.sqlite3")
    mirror_link = link(mirror_host, "z")
    client.files[mirror_link] = identity
    mirror = await submit(engine, mirror_link)
    await ticks(engine)
    record = await only_request(repository, mirror.id)
    assert (await routes(record.id))[0] == ("alldebrid", "identified", None)
    assert mirror_link in client.unlocks                 # prepared by its ordinary resolution
    (current,) = await repository.artifacts(owner.id)
    assert [candidate.source_identity.key for candidate in current.candidates
            if candidate.provider_id == "alldebrid"].count(mirror_host) == (1 if mirror_host == HOSTS[0] else 0)


@pytest.mark.parametrize("ending", ["restart", "cancel", "pause"])
async def test_an_identification_decision_owed_across_restart_cancel_and_pause(tmp_path, monkeypatch, ending):
    client, repository, engine, executor, owner, _artifact = await running_owner(tmp_path, monkeypatch, "life.sqlite3")
    target = link(HOSTS[1], "a" if ending == "restart" else "b")
    client.files[target] = ARCHIVE if ending == "restart" else OTHER

    async def interrupted(record, candidates):
        return None                       # the process ends after the identity answer is durable

    monkeypatch.setattr(engine, "_identification_decision", interrupted)
    transfer = await submit(engine, target)
    await ticks(engine, 2)
    record = await only_request(repository, transfer.id)
    assert record.state == "materializing" and await repository.identification_pending(record.id)
    assert not await repository.artifacts(transfer.id) and target not in client.unlocks
    if ending == "cancel":
        await engine.cancel(transfer.id)
    elif ending == "pause":
        await engine.pause(transfer.id)

    _client, repository, restarted, _executor = await build(tmp_path, monkeypatch, "life.sqlite3",
                                                            client=client, db=False)
    await ticks(restarted)
    record = await only_request(repository, transfer.id)
    if ending == "restart":
        assert record.state == "resolved" and (await repository.get(transfer.id)).state == TransferState.CONSOLIDATED
        assert target not in client.unlocks
    elif ending == "cancel":
        assert (await repository.get(transfer.id)).state == TransferState.CANCELLED
        assert target not in client.unlocks and not await repository.artifacts(transfer.id)
    else:
        # Paused: the owed decision waits -- nothing decided, nothing prepared,
        # nothing created. Resume decides it (unmatched) and the route prepares it.
        assert record.state == "materializing" and target not in client.unlocks
        assert not await repository.artifacts(transfer.id)
        await restarted.resume(transfer.id)
        await ticks(restarted)
        assert client.unlocks.count(target) == 1
        assert [route[1] for route in await routes(record.id)] == ["identified", "resolved"]


async def test_identification_is_asked_only_where_the_provider_says_it_applies():
    """``identifies`` is the provider's own applicability: an identifying
    provider identifies hoster links, never magnets or torrent files, which
    resolve exactly as today (no ``link/infos`` read)."""
    client = Hosters()
    provider = Attesting(client)
    magnet = TransferRequest("magnet", "magnet:?xt=urn:btih:" + "a" * 40, "m")
    torrent = TransferRequest("torrent", b"d4:infod4:name1:aee", "t.torrent")
    assert provider.identifies(TransferRequest("https", link(HOSTS[0], "a"), "a")) is True
    assert provider.identifies(magnet) is False and provider.identifies(torrent) is False
    assert await provider.identify(magnet) is None and await provider.identify(torrent) is None
    assert client.infos == []
