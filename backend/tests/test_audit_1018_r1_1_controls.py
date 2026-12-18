"""AUDIT-1.0.18 R1-1 positive controls: what AllDebrid's own manifest produced
still resolves -- at first, after a restart -- and the provenance rule is
core's, neutral and durable: kept in the request's row, never in the request.

Same world as ``test_audit_1018_r1_1_member_provenance`` (real engine,
repository, registry and providers; AllDebrid's HTTP ``_post`` and the
executor are fakes). No network, no live provider.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import test_alldebrid_delayed_generation as G
import test_early_source_identification as E
from test_audit_1018_r1_1_member_provenance import alldebrid_calls, run, world
from providers.alldebrid.client import delayed_address, parse_delayed_address
from providers.alldebrid.provider import AllDebridProvider
from providers.alldebrid.translation import delayed_resource
from transfers import codec
from transfers.engine import TransferEngine as LowerEngine
from transfers.errors import Category, TransferError
from transfers.models import ProviderResource, SourceEntry, TransferRequest

pytestmark = pytest.mark.asyncio

no_in_call_wait = G.no_in_call_wait
CORE = Path(__file__).resolve().parents[1] / "transfers"


async def test_a_core_produced_delayed_member_resolves_and_is_stamped_alldebrids(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "legit.sqlite3")
    url = G.delayed(w, E.HOSTS[0], "own", "own.rar", 5000)
    transfer = await E.submit(w.engine, url)
    await G.resolve(w)
    w.client.ready.add(url)
    await run(w, passes=4)

    member = next(record for record in await w.repository.requests(transfer.id) if record.parent_id is not None)
    assert member.request.producer == "alldebrid"
    assert parse_delayed_address(member.request.payload) == (f"job-{url}", url)
    assert await w.repository.bound_route_provider(member.id) == "alldebrid"
    (artifact,) = await w.repository.artifacts(transfer.id)
    candidate = artifact.candidates[artifact.selected]
    assert candidate.provider_id == "alldebrid"
    assert candidate.endpoints[0].address == "https://dl.example.org/gen/own.rar"
    assert {value for endpoint, value in alldebrid_calls(w)} == {url, f"job-{url}"}   # its own id only
    assert w.client.unlocks.count(url) == 1


async def test_a_core_produced_member_still_resolves_after_a_restart(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "legit-restart.sqlite3")
    url = G.delayed(w, E.HOSTS[0], "r", "restart.rar", 5000)
    transfer = await E.submit(w.engine, url)
    await G.resolve(w)
    await G.advance(w, passes=2)

    restarted = await world(tmp_path, monkeypatch, "legit-restart.sqlite3", client=w.client, clock=w.clock,
                            db=False)
    assert restarted.provider is not w.provider
    w.client.ready.add(url)
    await run(restarted, passes=4)

    (artifact,) = await restarted.repository.artifacts(transfer.id)
    assert artifact.candidates[artifact.selected].endpoints[0].address == "https://dl.example.org/gen/restart.rar"
    assert w.client.unlocks.count(url) == 1


async def test_the_claim_point_holds_a_member_claim_only_for_its_producer(tmp_path, monkeypatch):
    w = await world(tmp_path, monkeypatch, "claim.sqlite3")
    address = delayed_address("job-1", E.link(E.HOSTS[0], "a"))
    chosen = {producer: (w.registry.provider_route(TransferRequest("https", address, "a", producer=producer))
                         .provider.descriptor.id) for producer in ("alldebrid", "multimeta", "")}
    assert chosen["alldebrid"] == "alldebrid"
    assert chosen["multimeta"] != "alldebrid" and chosen[""] != "alldebrid"


async def test_the_provider_honours_only_the_generation_its_parent_resource_names():
    client = G.Generations()
    provider = AllDebridProvider(client=client)
    url, other = E.link(E.HOSTS[0], "p"), E.link(E.HOSTS[0], "q")
    client.files[url] = ("p.rar", 9)
    client.ready.add(url)
    parent = delayed_resource(f"job-{url}", url, deadline=10_000.0, name="p.rar", size=9)
    member = TransferRequest("https", delayed_address(f"job-{url}", url), "p.rar", producer="alldebrid")

    (candidate,) = (await provider.resolve(
        replace(member, produced_from=parent))).candidates
    assert candidate.endpoints[0].address == "https://dl.example.org/gen/p.rar"
    assert client.posts == [("link/delayed", f"job-{url}")]

    for foreign in (delayed_resource("job-elsewhere", url, deadline=10_000.0),          # another generation
                    delayed_resource(f"job-{url}", other, deadline=10_000.0),           # another link
                    ProviderResource("multimeta", {"name": "x", "files": []})):       # another integration
        client.posts.clear()
        with pytest.raises(TransferError) as refused:
            await provider.resolve(replace(member, produced_from=foreign))
        assert refused.value.error.category == Category.UNSUPPORTED_REQUEST and client.posts == []


async def test_provenance_is_never_part_of_the_request_its_identity_or_its_encoding():
    """CI round 1: provenance is the row's, not the request's -- a member request stays
    provider-neutral and two routes issuing the same member issue equal requests."""
    parent = delayed_resource("job-1", "https://h.test/a", deadline=1.0)
    plain = TransferRequest("https", "https://h.test/a", "a")
    request = replace(plain, producer="alldebrid", produced_from=parent)
    assert request == plain and replace(plain, producer="multimeta") == request
    assert codec.dump(request) == codec.dump(plain)                     # payload, alternates, refresh_request alike
    entry = SourceEntry("a", 1, "a", request, alternates=(request,))
    assert "producer" not in codec.dump(entry) and "job-1" not in codec.dump(entry)
    # A stored request never supplies it, whatever its JSON says.
    forged = codec.load(codec.dump(plain)) | {"producer": "alldebrid"}
    assert codec.request(forged).producer == ""
    assert codec.provenanced(plain, "alldebrid").producer == "alldebrid" and codec.provenanced(plain, None) is plain


async def test_a_stored_member_keeps_its_provenance_in_its_row_never_its_payload(tmp_path, monkeypatch):
    from db.database import get_db

    w = await world(tmp_path, monkeypatch, "row.sqlite3")
    url = G.delayed(w, E.HOSTS[0], "row", "row.rar", 5000)
    transfer = await E.submit(w.engine, url)
    await G.resolve(w)
    w.client.ready.add(url)
    await run(w, passes=4)
    async with get_db() as db:
        rows = await db.fetchall("SELECT parent_id,payload,metadata,producer FROM transfer_requests WHERE transfer_id=?",
                                 (transfer.id,))
    (root,) = [row for row in rows if row["parent_id"] is None]
    (member,) = [row for row in rows if row["parent_id"] is not None]
    assert root["producer"] is None and member["producer"] == "alldebrid"
    assert all("producer" not in (row[column] or "") for row in rows for column in ("payload", "metadata"))
    (loaded,) = [record for record in await w.repository.requests(transfer.id) if record.parent_id]
    assert loaded.request.producer == "alldebrid"


async def test_core_stamps_the_producing_integration_whatever_the_manifest_said():
    claimed = TransferRequest("https", delayed_address("job-1", "https://h.test/a"), "a", producer="alldebrid")
    entry = SourceEntry("a", 1, "a", claimed, alternates=(TransferRequest("https", "https://h.test/b", "a"),))
    ((stamped,), _supplied) = LowerEngine._split_member_credentials((entry,), "multimeta")
    assert stamped.request.producer == "multimeta"
    assert [item.producer for item in stamped.alternates] == ["multimeta"]


async def test_core_names_no_provider_in_the_provenance_rule():
    for name in ("registry.py", "applicability.py", "_engine_base.py", "engine.py", "convergence_engine.py",
                 "models.py", "codec.py", "_repository_base.py", "repository.py", "canonical.py"):
        assert "alldebrid" not in (CORE / name).read_text().casefold(), name


async def test_an_own_delayed_members_evidence_material_is_issued_with_its_rows_provenance(tmp_path, monkeypatch):
    """CI round 1, review N-1: a decision's sample of its OWN AllDebrid member issues
    material from the deciding record's request (which carries the row's ``producer``),
    as dispatch does -- not from the stored candidate's ``refresh_request``, which never
    carries it, so AllDebrid's refresh guard would refuse it with no call."""
    from transfers._engine_base import _EvidenceAuth

    w = await world(tmp_path, monkeypatch, "evidence.sqlite3")
    url = G.delayed(w, E.HOSTS[0], "ev", "ev.rar", 5000)
    transfer = await E.submit(w.engine, url)
    await G.resolve(w)
    w.client.ready.add(url)
    await run(w, passes=4)
    (member,) = [record for record in await w.repository.requests(transfer.id) if record.parent_id]
    (artifact,) = await w.repository.artifacts(transfer.id)
    candidate = artifact.candidates[artifact.selected]
    assert candidate.refresh_request is not None and candidate.refresh_request.producer == ""   # stored: none
    w.client.delayed.discard(url)                                   # a re-issue now answers at once
    unlocks = w.client.unlocks.count(url)

    auth = _EvidenceAuth(w.engine, transfer.id, await w.engine._lineage(transfer.id, member.id), (candidate,), member)
    issued = await auth.material(candidate)

    assert w.client.unlocks.count(url) == unlocks + 1
    assert issued.endpoints[0].address.endswith("/ev.rar")
