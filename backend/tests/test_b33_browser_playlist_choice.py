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
    """Defence in depth at the owner only (``ExternalClients._may_choose``): a principal whose role
    holds no ``transfers.destroy``. No admitted browser token carries one -- the authentication
    boundary admits only Admin and User browser tokens -- so this is not the production negative
    control; that is ``test_through_the_route_a_person_who_may_not_choose_files_has_no_browser_to_answer_with``."""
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


# ── Through the browser route, as a connected browser reaches it (AUDIT-1.0.15 Q02) ──────────────
#
# The proofs above drive the external-client owner with a constructed principal. These go through the
# real application object (``main.app``): its authentication boundary resolves each request's own
# browser token (``auth.accounts.resolve_token``: only an active Admin or User account's browser token is
# admitted), ``authorize_request`` admits the browser client, and the browser routes call the same
# owner -- over the same synthetic held playlist (``_handoff_lab``). Each refusal is checked for what it
# leaves unchanged, not only for its status.

FIREFOX = "moz-extension://5b1f0c9e-2d55-4d5e-9b51-6a2f1d0c7e11"


async def _served_playlist(tmp_path, monkeypatch):
    import httpx
    import main
    from auth import accounts
    repository, engine, service, _extraction = await _handoff_lab(tmp_path, monkeypatch)
    monkeypatch.setitem(main.app.state._state, "application", service)
    una = await accounts.create_local_account("una", "correct horse battery staple", role="user")
    browsers = {"una": (await accounts.issue_browser_token(una.id, "Una's Firefox"))[1],
                "una-second": (await accounts.issue_browser_token(una.id, "Una's other Firefox"))[1],
                "owner": (await accounts.issue_browser_token(accounts.DEFAULT_ADMIN_ID, "Owner's Firefox"))[1]}
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
                               base_url="http://127.0.0.1")

    async def call(method, path, browser, **kwargs):
        response = await client.request(method, path, headers={"Origin": FIREFOX, "Authorization": f"Bearer {browsers[browser]}"},
                                        **kwargs)
        return response.status_code, response.json()

    status, job = await call("POST", "/api/browser/v1/jobs", "una", json={
        "idempotency_key": "k-playlist", "grouping": "individual", "source": {"kind": "links", "links": [PLAYLIST]}})
    assert status == 201, job
    await drive(engine)
    (row,) = await _rows("SELECT demand_id FROM external_jobs WHERE id=?", job["id"])
    (demand,) = await _rows("SELECT transfer_id FROM transfer_demands WHERE id=?", row["demand_id"])
    return repository, engine, client, call, job["id"], int(demand["transfer_id"]), una


async def _untouched(repository, engine, parent):
    """The choice is still pending, exactly as it was, and nothing was handed off."""
    view = await repository.file_selection_presentation(parent, now=engine.clock())
    return view["decision"] == "pending" and not await _rows("SELECT id FROM torrents WHERE hash LIKE 'handoff:%'")


async def test_through_the_route_only_the_browser_that_sent_the_playlist_sees_or_answers_its_choice(tmp_path, monkeypatch):
    repository, engine, client, call, job, parent, _una = await _served_playlist(tmp_path, monkeypatch)
    try:
        path = f"/api/browser/v1/jobs/{job}/selection"
        status, view = await call("GET", path, "una")
        assert status == 200 and view["awaiting"] is True and view["decidable"] is True
        ids = [entry["entry_id"] for entry in view["entries"]]
        # Another admitted browser -- another account's (an Admin's), or the same person's other browser
        # (another client) -- neither sees nor answers it: the job is indistinguishable from none.
        for other in ("owner", "una-second"):
            assert (await call("GET", path, other))[0] == 404, other
            status, refused = await call("POST", path, other, json={"manifest_id": view["manifest_id"], "entry_ids": ids[:1]})
            assert status == 404 and refused["detail"]["code"] == "job_not_found", (other, refused)
            assert await _untouched(repository, engine, parent), other
        # A manifest that is not the one offered is refused and changes nothing.
        status, refused = await call("POST", path, "una", json={"manifest_id": "not-the-offered-manifest", "entry_ids": ids[:1]})
        assert status == 409 and refused["detail"]["code"] == "selection_not_pending", refused
        assert await _untouched(repository, engine, parent)
        # The positive control: the same browser, the same request, its own job's demand alone.
        status, answered = await call("POST", path, "una", json={"manifest_id": view["manifest_id"], "entry_ids": [ids[0], ids[2]]})
        assert status == 200 and answered["chosen"] == 2, answered
        await drive(engine)
        members = await _rows("SELECT id, name, status, hash FROM torrents WHERE hash LIKE 'handoff:%' ORDER BY id")
        assert sorted(member["name"] for member in members) == sorted(
            entry["name"] for entry in view["entries"] if entry["entry_id"] in {ids[0], ids[2]})
        member_demands = await _rows("SELECT id, transfer_id, withdrawn_at FROM transfer_demands WHERE transfer_id IN "
                                     f"({','.join('?' * len(members))}) ORDER BY id", *[m["id"] for m in members])
        # The parent was handed off: a second answer (its old manifest, or every entry) is refused, and
        # the independent members and their demands stay exactly as they are.
        assert (await call("GET", path, "una"))[1] == {"awaiting": False}
        for entry_ids in (ids, ids[1:2]):
            status, refused = await call("POST", path, "una", json={"manifest_id": view["manifest_id"], "entry_ids": entry_ids})
            assert status == 409 and refused["detail"]["code"] == "selection_not_pending", refused
        assert await _rows("SELECT id, name, status, hash FROM torrents WHERE hash LIKE 'handoff:%' ORDER BY id") == members
        assert await _rows("SELECT id, transfer_id, withdrawn_at FROM transfer_demands WHERE transfer_id IN "
                           f"({','.join('?' * len(members))}) ORDER BY id", *[m["id"] for m in members]) == member_demands
    finally:
        await client.aclose()


async def test_through_the_route_a_playlist_someone_else_also_needs_is_never_chosen_by_one_browser(tmp_path, monkeypatch):
    repository, engine, client, call, job, parent, _una = await _served_playlist(tmp_path, monkeypatch)
    try:
        path = f"/api/browser/v1/jobs/{job}/selection"
        _status, view = await call("GET", path, "una")
        async with database.get_db() as db:
            await db.execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at) "
                             "VALUES(?,?,?,?,?)", ("other-demand", parent, "account-2", "submission", time.time()))
            await db.commit()
        status, shared = await call("GET", path, "una")
        assert status == 200 and shared["awaiting"] is True and shared["decidable"] is False
        status, refused = await call("POST", path, "una", json={"manifest_id": view["manifest_id"],
                                                                "entry_ids": [view["entries"][0]["entry_id"]]})
        assert status == 409 and refused["detail"]["code"] == "selection_elsewhere", refused
        assert await _untouched(repository, engine, parent)
    finally:
        await client.aclose()


async def test_through_the_route_a_demand_arriving_after_eligibility_is_refused_at_the_commit(tmp_path, monkeypatch):
    """The browser's eligibility is decided (its job's demand is the transfer's only one); another
    account's request for the same transfer arrives before the choice commits. The commit's own
    transaction re-reads the outstanding demand (``expected_demand``) and refuses, changing nothing.
    The arrival is placed deterministically, at the one call between the decision and the commit."""
    import main
    repository, engine, client, call, job, parent, _una = await _served_playlist(tmp_path, monkeypatch)
    service = main.app.state.application
    commit = service.confirm_file_selection
    arrived = []

    async def competing_then_commit(transfer_id, manifest_id, entry_ids, *, expected_demand=None):
        assert expected_demand == frozenset({(await _rows("SELECT demand_id FROM external_jobs WHERE id=?", job))[0]["demand_id"]})
        async with database.get_db() as db:
            await db.execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at) "
                             "VALUES(?,?,?,?,?)", ("late-demand", transfer_id, "account-2", "submission", time.time()))
            await db.commit()
        arrived.append(transfer_id)
        return await commit(transfer_id, manifest_id, entry_ids, expected_demand=expected_demand)

    monkeypatch.setattr(service, "confirm_file_selection", competing_then_commit)
    try:
        path = f"/api/browser/v1/jobs/{job}/selection"
        _status, view = await call("GET", path, "una")
        status, refused = await call("POST", path, "una", json={"manifest_id": view["manifest_id"],
                                                                "entry_ids": [view["entries"][0]["entry_id"]]})
        assert arrived == [parent]
        assert status == 409 and refused["code"] == "transfer.demand_changed", refused
        assert await _untouched(repository, engine, parent)
    finally:
        await client.aclose()


async def test_through_the_route_a_person_who_may_not_choose_files_has_no_browser_to_answer_with(tmp_path, monkeypatch):
    """A ReadOnly account cannot hold a browser (``BROWSER_ROLES``): a browser whose person becomes
    ReadOnly is refused at the authentication boundary on its next request, before any route, and its
    job's choice stays exactly as it was. (``test_a_person_who_may_not_choose_files_answers_nothing``
    above is the owner's own defence in depth for such a principal, which no admitted token carries.)"""
    from auth import accounts
    repository, engine, client, call, job, parent, una = await _served_playlist(tmp_path, monkeypatch)
    try:
        path = f"/api/browser/v1/jobs/{job}/selection"
        _status, view = await call("GET", path, "una")
        await accounts.set_role(accounts.DEFAULT_ADMIN_ID, una.id, "readonly")
        assert (await call("GET", path, "una"))[0] == 401
        status, _ = await call("POST", path, "una", json={"manifest_id": view["manifest_id"],
                                                          "entry_ids": [view["entries"][0]["entry_id"]]})
        assert status == 401
        assert await _untouched(repository, engine, parent)
    finally:
        await client.aclose()
