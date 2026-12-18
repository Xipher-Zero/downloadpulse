"""AUDIT-1.0.18 R1-1: an AllDebrid delayed address has no authority of its own.

AllDebrid's delayed-generation member address
(``https://api.alldebrid.com/v4/link/delayed?id=X&link=Y``) is AllDebrid's own
member only when AllDebrid's own manifest produced it (core's provenance stamp,
``TransferRequest.producer``) and only bound to the parent resource it was
decomposed from (``TransferRequest.produced_from``). Submitted directly, or as
a metalink's member, it is an ordinary link: it is never claimed as
AllDebrid's member, never reads another transfer's generation (``link/delayed``)
and never unlocks its ``link`` outside ordinary routing.

Real engine, repository, registry, AllDebrid, Multimeta and General HTTP
providers; only AllDebrid's HTTP ``_post`` (``test_alldebrid_delayed_generation
.Generations``) and the executor are fakes. No network, no live provider.
"""
from __future__ import annotations

import types

import pytest

import db.database as database
import test_alldebrid_delayed_generation as G
import test_early_source_identification as E
from integrations.runtime_state import ProviderRuntimeStateStore
from providers.alldebrid.client import delayed_address, parse_delayed_address
from providers.alldebrid.host_runtime import AllDebridHostMaintenance
from providers.alldebrid.provider import AllDebridProvider
from providers.general_http.provider import GeneralHttpProvider
from providers.multimeta.provider import MultimetaProvider
from transfers.convergence_engine import TransferEngine
from transfers.models import TransferRequest
from transfers.policy import TransferPolicy
from transfers.recovery_repository import TransferRepository
from transfers.registry import IntegrationRegistry

pytestmark = pytest.mark.asyncio

no_in_call_wait = G.no_in_call_wait     # the autouse guard: no provider call may wait


async def world(tmp_path, monkeypatch, name, *, client=None, clock=None, db=True):
    """The C2 world (``G.build``) plus Multimeta: a metalink's members are
    routed by the same competition."""
    if db:
        monkeypatch.setattr(database, "DB_PATH", tmp_path / name)
        await database.init_db()
    client = client or G.Generations()
    clock = clock or E.Clock()
    repository = TransferRepository()
    registry = IntegrationRegistry()
    alldebrid = AllDebridProvider(client=client)
    alldebrid._clock = clock
    executor = E.HttpExecutor(repository.authorize_execution)
    registry.register_provider(alldebrid)
    registry.register_provider(GeneralHttpProvider())
    registry.register_provider(MultimetaProvider())
    registry.register_executor(executor)
    engine = TransferEngine(repository, registry, download_root=str(tmp_path / "downloads"), clock=clock,
                            policy=TransferPolicy(max_active_executions=1, resolution_concurrency=3))
    await engine.initialize()
    store = ProviderRuntimeStateStore()
    await store.start()
    maintenance = AllDebridHostMaintenance(store, clock=E.Clock())
    maintenance.bind(alldebrid, initial=True)
    await maintenance.start()
    await maintenance.maintain()
    return types.SimpleNamespace(client=client, clock=clock, repository=repository, engine=engine,
                                 registry=registry, provider=alldebrid, executor=executor)


def victim(world):
    """Another transfer's generation, finished on the server's one account."""
    url = G.delayed(world, E.HOSTS[0], "victim", "victim-secret.rar", 4242)
    world.client.ready.add(url)
    return url, f"job-{url}"


def attacker_link(world):
    url = E.link(E.HOSTS[1], "mine")
    world.client.files[url] = ("mine.rar", 77)
    return url


def alldebrid_calls(world):
    return [(endpoint, value) for endpoint, value in world.client.posts
            if endpoint in {"link/delayed", "link/unlock"}]


async def requests_of(world, transfer_id):
    return await world.repository.requests(transfer_id)


async def run(world, passes=4):
    for _ in range(passes):
        world.clock.value += 31.0
        await G.bounded(world.engine.tick())


# -- S1 / S4: the claim point ---------------------------------------------------------

async def test_s1_a_submitted_delayed_address_is_not_claimed_as_alldebrids_member(tmp_path, monkeypatch):
    """Routing alone: nothing names AllDebrid for a submitted address of this shape."""
    w = await world(tmp_path, monkeypatch, "s1-route.sqlite3")
    _url, victim_id = victim(w)
    crafted = TransferRequest("https", delayed_address(victim_id, attacker_link(w)), "x.rar")
    assert parse_delayed_address(crafted.payload) is not None
    route = w.registry.provider_route(crafted)
    assert route.provider is None or route.provider.descriptor.id != "alldebrid"
    assert "alldebrid" not in {provider.descriptor.id for provider in w.registry.eligible_providers(crafted)}


# -- S1 / S3 / S4 end to end: a submitted root -----------------------------------------

async def test_s3_a_submitted_address_never_reads_another_transfers_generation(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "s3-root.sqlite3")
    _url, victim_id = victim(w)
    crafted = delayed_address(victim_id, attacker_link(w))
    transfer = await w.engine.submit((TransferRequest("https", crafted, "x.rar"),), name="x.rar",
                                     deduplicate=False)
    await run(w)

    assert alldebrid_calls(w) == []                       # no link/delayed of the victim id, no unlock
    for artifact in await w.repository.artifacts(transfer.id):
        assert all(candidate.provider_id != "alldebrid" for candidate in artifact.candidates)
        assert all("dl.example.org/gen/" not in (endpoint.address or "")
                   for candidate in artifact.candidates for endpoint in candidate.endpoints)


async def test_s4_an_unknown_id_never_unlocks_the_submitted_link_outside_routing(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "s4-root.sqlite3")
    mine = attacker_link(w)
    w.client.unknown.add("never-issued")
    transfer = await w.engine.submit((TransferRequest("https", delayed_address("never-issued", mine), "x.rar"),),
                                     name="x.rar", deduplicate=False)
    await run(w, passes=6)

    assert ("link/unlock", mine) not in w.client.posts and alldebrid_calls(w) == []
    (record,) = await requests_of(w, transfer.id)
    assert await w.repository.bound_route_provider(record.id) != "alldebrid"


# -- S2: a metalink's member -------------------------------------------------------------

def meta4(source: str) -> bytes:
    escaped = source.replace("&", "&amp;")
    return ('<?xml version="1.0" encoding="UTF-8"?><metalink xmlns="urn:ietf:params:xml:ns:metalink">'
            f'<file name="x.rar"><size>4242</size><url>{escaped}</url></file></metalink>').encode()


async def test_s2_a_metalink_member_of_this_shape_is_an_ordinary_link(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "s2-meta.sqlite3")
    _url, victim_id = victim(w)
    crafted = delayed_address(victim_id, attacker_link(w))
    transfer = await w.engine.submit((TransferRequest("meta4", meta4(crafted), "list.meta4"),),
                                     name="list.meta4", deduplicate=False)
    await run(w, passes=6)

    members = [record for record in await requests_of(w, transfer.id) if record.parent_id is not None]
    assert [record.request.payload for record in members] == [crafted]     # it was decomposed
    assert alldebrid_calls(w) == []
    for record in members:
        assert await w.repository.bound_route_provider(record.id) != "alldebrid"


# -- the provider's own binding (c) -------------------------------------------------------

async def test_c_the_provider_refuses_an_unbound_address_without_any_call():
    client = G.Generations()
    provider = AllDebridProvider(client=client)
    url = E.link(E.HOSTS[0], "v")
    client.files[url] = ("v.rar", 9)
    client.ready.add(url)
    from transfers.errors import Category, TransferError
    with pytest.raises(TransferError) as refused:
        await provider.resolve(TransferRequest("https", delayed_address(f"job-{url}", url), "v.rar"))
    assert refused.value.error.category == Category.UNSUPPORTED_REQUEST
    assert client.posts == [] and client.unlocks == []


async def test_c_a_refresh_of_an_unproduced_address_never_unlocks():
    from transfers.errors import Category, TransferError
    from transfers.models import Endpoint, TransferCandidate
    client = G.Generations()
    provider = AllDebridProvider(client=client)
    mine = E.link(E.HOSTS[1], "mine")
    client.files[mine] = ("mine.rar", 77)
    crafted = TransferRequest("https", delayed_address("never-issued", mine), "x.rar")
    candidate = TransferCandidate("x.rar", (Endpoint("https", "", transient=True),), 0,
                                  provider_id="alldebrid", refresh_request=crafted)
    with pytest.raises(TransferError) as refused:
        await provider.refresh(candidate)
    assert refused.value.error.category == Category.UNSUPPORTED_REQUEST
    assert client.unlocks == [] and client.posts == []
