"""B3-3 (operator validation, 2026-12-12): a browser answers its own playlist's choice.

Reported: a playlist sent from the extension with "Entire playlist" sat at
"Preparing" there, while DownloadPulse held it at Select entries. The extension
may now show that same choice and answer it, within the boundaries its controls
keep (approved by the operator on that condition): only its own job; only the
pending choice DownloadPulse itself offers, by DownloadPulse's own entry ids;
decided only while its request is the transfer's one demand and the person's
role may choose files; committed through the dialog's own owner. Cancel is the
job's own withdrawal (unchanged).
"""
from __future__ import annotations

import time

import pytest
from test_v113_alternative_source_groups import drive
from test_v113_media_downloads import MEMBERS, PLAYLIST, _handoff_lab, _rows

from auth.models import AuthMechanism, Principal
from db import database
from external.service import ExternalClients, ExternalRefused
from transfers.models import SubmissionDemand

pytestmark = pytest.mark.asyncio

PUBLIC_ENTRY = {"entry_id", "name", "size_bytes"}


def _person(role="user", account="account-1"):
    return Principal(authenticated=True, mechanism=AuthMechanism.API_TOKEN, account_id=account, role=role,
                     credential_id="t-1", client_id="c-1", credential_kind="browser")


async def _held_playlist(tmp_path, monkeypatch, *, grouping="individual"):
    """A playlist a browser sent as it does (selection ``all``, the scope chosen),
    held at Select entries: core makes a collection of independent members the
    person's to choose whatever the submission asked."""
    repository, engine, service, _extraction = await _handoff_lab(tmp_path, monkeypatch)
    demand = SubmissionDemand("account-1")
    parent = (await service.submit_links([PLAYLIST], grouping=grouping, demand=demand))["id"]
    await drive(engine)
    job = {"id": "job-1", "demand_id": demand.id, "client_id": "c-1", "kind": "browser"}
    return repository, engine, ExternalClients(service), parent, job


async def test_the_held_playlist_is_shown_to_its_browser_with_the_dialogs_public_facts_only(tmp_path, monkeypatch):
    repository, engine, clients, parent, job = await _held_playlist(tmp_path, monkeypatch)
    view = await clients._selection_view(job, _person())
    assert view["awaiting"] is True and view["decidable"] is True
    assert len(view["entries"]) == 3 and all(set(entry) == PUBLIC_ENTRY for entry in view["entries"])
    presented = await repository.file_selection_presentation(parent, now=engine.clock())
    assert view["manifest_id"] == presented["manifest_id"]
    assert [entry["entry_id"] for entry in view["entries"]] == [entry["entry_id"] for entry in presented["entries"]]
    # No internal provenance and no source address crosses: only the dialog's own facts.
    assert not {"selection_id", "request_id", "provider_resource_id", "relative_path"} & set(view)
    assert not any(member in repr(view) for member in MEMBERS) and PLAYLIST not in repr(view)
    # Its job says it waits for its person's choice, not "Preparing".
    plan = await clients._plan(job)
    assert (plan.projection["reason"], plan.projection["actionability"]) == ("selection_required", "operator")


async def test_choosing_from_the_browser_is_the_dialogs_confirm_and_happens_once(tmp_path, monkeypatch):
    _repository, engine, clients, _parent, job = await _held_playlist(tmp_path, monkeypatch)
    view = await clients._selection_view(job, _person())
    ids = [entry["entry_id"] for entry in view["entries"]]
    # Only DownloadPulse's own entries: anything else is refused, nothing committed.
    with pytest.raises(ExternalRefused) as refused:
        await clients._choose(job, _person(), view["manifest_id"], ["not-an-entry"])
    assert refused.value.code == "invalid_request"
    assert (await clients._selection_view(job, _person()))["awaiting"] is True
    await clients._choose(job, _person(), view["manifest_id"], [ids[0], ids[2]])
    await drive(engine)
    handed = sorted(row["name"] for row in await _rows("SELECT name FROM torrents WHERE hash LIKE 'handoff:%'"))
    assert handed == sorted(entry["name"] for entry in view["entries"] if entry["entry_id"] in {ids[0], ids[2]})
    # Decided: nothing is waiting, and a second answer (from here or the dialog) changes nothing.
    assert await clients._selection_view(job, _person()) == {"awaiting": False}
    with pytest.raises(ExternalRefused) as refused:
        await clients._choose(job, _person(), view["manifest_id"], ids)
    assert refused.value.code == "selection_not_pending"
    assert len(await _rows("SELECT id FROM torrents WHERE hash LIKE 'handoff:%'")) == 2


async def test_a_grouped_playlist_is_chosen_the_same_way(tmp_path, monkeypatch):
    _repository, engine, clients, _parent, job = await _held_playlist(tmp_path, monkeypatch, grouping="grouped")
    view = await clients._selection_view(job, _person())
    assert view["awaiting"] is True and view["decidable"] is True
    await clients._choose(job, _person(), view["manifest_id"], [view["entries"][1]["entry_id"]])
    await drive(engine)
    assert await clients._selection_view(job, _person()) == {"awaiting": False}


async def test_a_person_who_may_not_choose_files_answers_nothing(tmp_path, monkeypatch):
    _repository, _engine, clients, _parent, job = await _held_playlist(tmp_path, monkeypatch)
    readonly = _person(role="readonly")
    view = await clients._selection_view(job, readonly)
    assert view["awaiting"] is True and view["decidable"] is False
    with pytest.raises(ExternalRefused) as refused:
        await clients._choose(job, readonly, view["manifest_id"], [view["entries"][0]["entry_id"]])
    assert refused.value.code == "selection_elsewhere"
    assert (await clients._selection_view(job, _person()))["awaiting"] is True


async def test_a_playlist_someone_else_also_needs_is_chosen_only_in_downloadpulse(tmp_path, monkeypatch):
    _repository, _engine, clients, parent, job = await _held_playlist(tmp_path, monkeypatch)
    async with database.get_db() as db:
        await db.execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at) "
                         "VALUES(?,?,?,?,?)", ("other-demand", parent, "account-2", "submission", time.time()))
        await db.commit()
    view = await clients._selection_view(job, _person())
    assert view["awaiting"] is True and view["decidable"] is False
    with pytest.raises(ExternalRefused) as refused:
        await clients._choose(job, _person(role="admin"), view["manifest_id"], [view["entries"][0]["entry_id"]])
    assert refused.value.code == "selection_elsewhere"


async def test_a_removed_job_has_nothing_to_choose(tmp_path, monkeypatch):
    _repository, _engine, clients, _parent, job = await _held_playlist(tmp_path, monkeypatch)
    view = await clients._selection_view(job, _person())
    async with database.get_db() as db:
        await db.execute("UPDATE transfer_demands SET withdrawn_at=?, withdrawn_by=? WHERE id=?",
                         (time.time(), "external:c-1", job["demand_id"]))
        await db.commit()
    assert await clients._selection_view(job, _person()) == {"awaiting": False}
    with pytest.raises(ExternalRefused) as refused:
        await clients._choose(job, _person(), view["manifest_id"], [view["entries"][0]["entry_id"]])
    assert refused.value.code == "job_withdrawn"
