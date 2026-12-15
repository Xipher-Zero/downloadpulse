"""WS2 (1.0.16): a browser answers its own download's sign-in, and places its
person's own downloads in DownloadPulse's queue.

WS2.1: DownloadPulse alone decides a transfer needs input and what it may be.
The browser that sent the download sees that same question (its public
descriptor, the one the application shows) and answers it through the
application's own input command -- only for its own job, only the current
challenge (id and generation), only while its request is the transfer's one
demand and its person may answer input. An answer acknowledges receipt only;
nothing submitted is kept, echoed or logged.

WS2.2: the browser rearranges its person's own downloads within the places
they already hold in the queue: every other download keeps its place, nothing
is promoted, nothing running is interrupted, and a stale or shared order is
refused unchanged.
"""
from __future__ import annotations

import json
import time
import uuid

import pytest
import pytest_asyncio

import db.database as database
from auth.models import AuthMechanism, Principal
from external.service import ExternalClients, ExternalRefused
from fake_integrations import MemoryExecutor, ParcelProvider
from test_input_required_lifecycle import AuthParcelProvider, base  # noqa: F401 -- fixture
from transfers.models import SubmissionDemand, TransferRequest, TransferState

pytestmark = pytest.mark.asyncio

USER, SECRET = "provider-user-sentinel", "provider-password-sentinel"
FIREFOX = "moz-extension://5b1f0c9e-2d55-4d5e-9b51-6a2f1d0c7e11"


def _person(account="account-1", client="c-1", role="user"):
    return Principal(authenticated=True, mechanism=AuthMechanism.API_TOKEN, account_id=account, role=role,
                     credential_id=client, client_id=client, credential_kind="browser")


async def _job(transfer_id: int, *, client="c-1", account="account-1", demand_id=None) -> str:
    """An external browser job on the transfer's demand (as ``_reserve``/``_accept`` leave it)."""
    async with database.get_db() as db:
        if demand_id is None:
            demand_id = (await db.fetchone("SELECT id FROM transfer_demands WHERE transfer_id=? AND withdrawn_at IS NULL",
                                           (int(transfer_id),)))["id"]
        job_id = "job-" + uuid.uuid4().hex
        await db.execute(
            """INSERT INTO external_jobs(id,client_id,account_id,credential_id,idempotency_key,intent_digest,
                   source_kind,source_summary,category,profile_id,profile_snapshot,display_name,reserved_demand_id,
                   demand_id,delivery_id,created_at,accepted_at,updated_at,kind)
               VALUES(?,?,?,?,?,?,'links','{}','','','{}','',?,?,?,1,1,1,'browser')""",
            (job_id, client, account, client, job_id, "d", str(uuid.uuid4()), demand_id, "dlv_" + job_id))
        await db.commit()
    return job_id


async def _another_demand(transfer_id: int, account="account-2") -> None:
    async with database.get_db() as db:
        await db.execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at) VALUES(?,?,?,?,?)",
                         ("other-" + uuid.uuid4().hex, int(transfer_id), account, "submission", time.time()))
        await db.commit()


async def _withdraw_only(demand_id: str) -> None:
    """The demand withdrawn, nothing else settled yet (as between two steps of one withdrawal)."""
    async with database.get_db() as db:
        await db.execute("UPDATE transfer_demands SET withdrawn_at=? WHERE id=?", (time.time(), str(demand_id)))
        await db.commit()


async def _job_demand(job: str) -> str:
    async with database.get_db() as db:
        return (await db.fetchone("SELECT demand_id FROM external_jobs WHERE id=?", (job,)))["demand_id"]


def _lineage_held(engine, transfer_id: int) -> bool:
    """Whether the broker holds anything of the transfer's: lineage material or identity, a lease, proven access."""
    broker = engine.inputs
    return (any(key[0] == transfer_id for key in broker._contexts)
            or any(entry[0][0] == transfer_id for entry in broker._tokens.values())
            or any(transfer_id in getattr(entry, "holders", ()) for entry in broker._proven.values()))


async def _db_text() -> str:
    async with database.get_db() as db:
        names = [row["name"] for row in await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
                 if not row["name"].startswith("sqlite_")]
        return json.dumps({name: await db.fetchall(f"SELECT * FROM {name}") for name in names}, sort_keys=True, default=str)


# The address a sign-in is asked for: its recipient (AUDIT-1.0.16 R2-1) is this server's origin.
SOURCE = "https://parcel.example/files/parcel.bin"


async def _asking(base, monkeypatch, source=SOURCE):
    from application.service import ApplicationService
    from auth import accounts
    repository, registry, engine, _now = base
    registry.register_provider(AuthParcelProvider())
    executor = MemoryExecutor(repository.authorize_execution)
    registry.register_executor(executor)
    transfer = await engine.submit((TransferRequest("auth-parcel", source, name="parcel.bin"),),
                                   demand=SubmissionDemand("account-1"))
    await engine.tick()
    assert (await repository.get(transfer.id)).state == TransferState.INPUT_REQUIRED
    service = ApplicationService(engine)
    monkeypatch.setattr(accounts, "owned_account_ids", _same_account)
    import external.service as owner
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    return repository, engine, ExternalClients(service), transfer.id, await _job(transfer.id)


@pytest_asyncio.fixture
async def asking(base, monkeypatch):
    """A download sent by account-1's browser that DownloadPulse holds at a sign-in."""
    return await _asking(base, monkeypatch)


async def _same_account(account_id):
    return [account_id]


async def _address(engine, challenge):
    """The address the challenged request's own consumer delivers an answer to (its payload)."""
    record = next(item for item in await engine.repository.requests(challenge.transfer_id)
                  if item.id == challenge.request_id)
    return record.resolvable.payload


def _answer(challenge, **values):
    return {"challenge_id": challenge["id"], "generation": challenge["generation"], "binding": challenge["binding"],
            "method": "username_password", **values}


# ── WS2.1 at the owner ───────────────────────────────────────────────────────

async def test_the_browser_sees_the_applications_own_question_and_its_answer_continues_the_same_transfer(asking):
    from transfers.input_required import challenge_recipient, public_challenge
    repository, engine, clients, transfer_id, job = asking
    view = await clients.input(_person(), job)
    assert view["awaiting"] is True and view["decidable"] is True
    # The same public descriptor the application's Downloads read model carries, nothing more -- with
    # the recipient core derives from the question's own bound target (AUDIT-1.0.16 R2-1).
    current = await engine.challenges.current(transfer_id)
    assert view["challenge"] == public_challenge(current, await challenge_recipient(repository, current))
    assert [method["method"] for method in view["challenge"]["methods"]] == ["username_password"]
    assert await clients.answer_input(_person(), job, _answer(view["challenge"], username=USER, password=SECRET)) \
        == {"accepted": True}
    await engine.tick()
    assert (await repository.get(transfer_id)).state == TransferState.TRANSFERRING
    assert await clients.input(_person(), job) == {"awaiting": False}
    # Nothing submitted reached durable state.
    text = await _db_text()
    assert USER not in text and SECRET not in text


async def test_a_refused_answer_is_a_new_question_and_the_old_one_is_never_answered_again(asking):
    repository, engine, clients, transfer_id, job = asking
    first = (await clients.input(_person(), job))["challenge"]
    await clients.answer_input(_person(), job, _answer(first, username="wrong", password="wrong"))
    await engine.tick()
    second = (await clients.input(_person(), job))["challenge"]
    assert second["subject"] == first["subject"] and second["generation"] == first["generation"] + 1
    assert second["id"] != first["id"]
    # The earlier question (its id, or its id under the new generation) is stale; the broker gets nothing.
    for stale in (_answer(first, username=USER, password=SECRET),
                  {**_answer(second, username=USER, password=SECRET), "challenge_id": first["id"]},
                  {**_answer(second, username=USER, password=SECRET), "generation": first["generation"]}):
        with pytest.raises(ExternalRefused) as refused:
            await clients.answer_input(_person(), job, stale)
        assert refused.value.code == "input_stale"
        assert not await engine.inputs.has(await engine.challenges.current(transfer_id))
    # A second answer while one waits for its outcome is the broker's duplicate: refused, the first kept.
    await clients.answer_input(_person(), job, _answer(second, username=USER, password=SECRET))
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(), job, _answer(second, username="late", password="late"))
    assert refused.value.code == "input_not_accepted"
    await engine.tick()
    assert (await repository.get(transfer_id)).state == TransferState.TRANSFERRING


async def test_only_the_questions_own_fields_are_taken_and_none_is_echoed(asking):
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    for body, code in (({**_answer(challenge, username=USER, password=SECRET), "token": "x"}, "invalid_request"),
                       ({**_answer(challenge, username=USER, password=SECRET), "generation": "1"}, "invalid_request"),
                       ({**_answer(challenge, username=USER, password=SECRET), "generation": True}, "invalid_request"),
                       (_answer(challenge, username=USER, private_key=SECRET), "input_not_accepted"),
                       (_answer(challenge, username=USER), "input_not_accepted"),
                       ({**_answer(challenge, username=USER, password=SECRET), "method": "username_private_key"},
                        "input_not_accepted")):
        with pytest.raises(ExternalRefused) as refused:
            await clients.answer_input(_person(), job, dict(body))
        assert refused.value.code == code, body
        assert SECRET not in repr(refused.value.body()) and USER not in repr(refused.value.body())
        assert not await engine.inputs.has(await engine.challenges.current(transfer_id))


async def test_an_answer_names_the_exact_presentation_it_was_given_for(asking):
    """AUDIT-1.0.16 G9-R F3: an answer carries the binding of the question it was
    shown (id, generation, recipient, methods, server identity); without one, or
    for another presentation of the same id and generation, the broker receives
    nothing. The binding changes with the recipient and with the methods."""
    from transfers.input_required import challenge_binding, username_private_key
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    assert challenge["recipient"] == "https://parcel.example"
    for body, code in (({key: value for key, value in _answer(challenge, username=USER, password=SECRET).items()
                         if key != "binding"}, "invalid_request"),
                       ({**_answer(challenge, username=USER, password=SECRET), "binding": "0" * 32}, "input_stale")):
        with pytest.raises(ExternalRefused) as refused:
            await clients.answer_input(_person(), job, dict(body))
        assert refused.value.code == code
        assert not await engine.inputs.has(await engine.challenges.current(transfer_id))
    current = await engine.challenges.current(transfer_id)
    assert challenge_binding(current, "https://parcel.example") == challenge["binding"]
    assert challenge_binding(current, "https://elsewhere.example") != challenge["binding"]
    from dataclasses import replace
    assert challenge_binding(replace(current, methods=(username_private_key(),)), "https://parcel.example") \
        != challenge["binding"]
    assert await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET)) \
        == {"accepted": True}


async def test_credentials_for_a_question_whose_recipient_is_unknown_are_never_accepted(base, monkeypatch):
    """G9-R F5: at the application's input command, not only in the clients: a
    question whose recipient cannot be established (an opaque source) takes no
    credentials, from a browser or from the app's own route."""
    _repository, engine, clients, transfer_id, job = await _asking(base, monkeypatch, source="opaque-source")
    challenge = (await clients.input(_person(), job))["challenge"]
    assert challenge["recipient"] == ""
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    assert refused.value.code == "input_not_accepted"
    with pytest.raises(ValueError):
        await clients.application.submit_input(transfer_id, challenge_id=challenge["id"], method="username_password",
                                               values={"username": USER, "password": SECRET})
    assert not await engine.inputs.has(await engine.challenges.current(transfer_id))
    from transfers.input_required import credential_bearing
    assert credential_bearing("username_password") and not credential_bearing("server_identity")


async def test_confirming_a_servers_identity_needs_no_recipient(base, monkeypatch):
    """G9-R round 2 R2-4: the recipient rule is for credentials only. The same
    recipient-less question, asking only to confirm the server's identity, is
    accepted through the application's input command."""
    from transfers.input_required import server_identity_confirmation, server_identity_required
    _repository, engine, clients, transfer_id, job = await _asking(base, monkeypatch, source="opaque-source")
    current = await engine.challenges.current(transfer_id)
    identity = await engine.challenges.replace(current, server_identity_required(
        server_identity_confirmation(), host="server.neutral.example", algorithm="ed25519",
        fingerprint="SHA256:fake-fingerprint-for-tests"))
    assert (await clients.input(_person(), job))["challenge"]["recipient"] == ""
    await clients.application.submit_input(transfer_id, challenge_id=identity.id, method="server_identity", values={},
                                           generation=identity.generation)
    assert await engine.inputs.has(await engine.challenges.current(transfer_id))


async def test_a_download_someone_else_also_needs_is_answered_only_in_downloadpulse(asking):
    _repository, engine, clients, transfer_id, job = asking
    await _another_demand(transfer_id)
    # Nothing of the question is shown: only that it is answered in DownloadPulse.
    assert await clients.input(_person(), job) == {"awaiting": True, "decidable": False}
    challenge = await engine.challenges.current(transfer_id)
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(role="admin"), job, {"challenge_id": challenge.id,
                                   "generation": challenge.generation, "binding": "any", "method": "username_password",
                                   "username": USER, "password": SECRET})
    assert refused.value.code == "input_elsewhere"
    assert not await engine.inputs.has(challenge)


async def test_a_demand_arriving_after_the_decision_is_refused_before_the_broker_receives_anything(asking, monkeypatch):
    """Decided against the job's own demand alone; another account's request arrives at the one call
    between that decision and the application's input command, whose engine re-reads the demand."""
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    submit, arrived = clients.application.submit_input, []

    async def competing(transfer, **kwargs):
        await _another_demand(transfer)
        arrived.append(kwargs["expected_demand"])
        return await submit(transfer, **kwargs)

    monkeypatch.setattr(clients.application, "submit_input", competing)
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    assert refused.value.code == "input_not_accepted" and len(arrived) == 1 and len(arrived[0]) == 1
    assert not await engine.inputs.has(await engine.challenges.current(transfer_id))


async def test_a_person_who_may_not_answer_input_and_a_removed_or_foreign_job_answer_nothing(asking):
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    readonly = _person(role="readonly")
    assert await clients.input(readonly, job) == {"awaiting": True, "decidable": False}
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(readonly, job, _answer(challenge, username=USER, password=SECRET))
    assert refused.value.code == "input_elsewhere"
    # Another browser of the same person, and another account's browser: no such job.
    for other in (_person(client="c-2"), _person(account="account-2", client="c-3")):
        for call in (clients.input(other, job),
                     clients.answer_input(other, job, _answer(challenge, username=USER, password=SECRET))):
            with pytest.raises(ExternalRefused) as refused:
                await call
            assert refused.value.code == "job_not_found"
    # Removed: nothing waits, and an answer is refused.
    await clients.withdraw(_person(), job)
    assert await clients.input(_person(), job) == {"awaiting": False}
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    assert refused.value.code == "job_withdrawn"
    assert await engine.challenges.current(transfer_id) is None or not await engine.inputs.has(
        await engine.challenges.current(transfer_id))


# ── WS2.2 at the owner ───────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def queued(base, monkeypatch):
    """Five downloads in the queue, interleaved: account-1's browser sent A1-A3,
    account-2 B1 and B2 -- global order [A1, B1, A2, B2, A3]. One slot, held by A1."""
    from application.service import ApplicationService
    import external.service as owner
    repository, registry, engine, _now = base
    registry.register_provider(ParcelProvider())
    executor = MemoryExecutor(repository.authorize_execution)
    registry.register_executor(executor)
    ids, jobs = {}, {}
    for name, account in (("A1", "account-1"), ("B1", "account-2"), ("A2", "account-1"), ("B2", "account-2"),
                          ("A3", "account-1")):
        transfer = await engine.submit((TransferRequest("parcel", name, name=name),), deduplicate=False,
                                       demand=SubmissionDemand(account))
        ids[name] = transfer.id
        if account == "account-1":
            jobs[name] = await _job(transfer.id)
    # Queue order as named: the earliest first, as ordinary submission leaves it.
    await repository.commit_queue_move(ids["A1"], expected=await repository.queue(),
                                       proposed=tuple(ids[name] for name in ("A1", "B1", "A2", "B2", "A3")),
                                       promotions={}, events=())
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    return repository, engine, ExternalClients(ApplicationService(engine)), ids, jobs


async def _named_queue(repository, ids):
    names = {value: key for key, value in ids.items()}
    return [names[member] for member in await repository.queue() if member in names]


async def test_the_browser_sees_its_own_downloads_in_queue_order_and_only_those(queued):
    _repository, _engine, clients, _ids, jobs = queued
    assert await clients.queue_order(_person()) == {"jobs": [jobs["A1"], jobs["A2"], jobs["A3"]]}
    assert await clients.queue_order(_person(client="c-2")) == {"jobs": []}
    assert await clients.queue_order(_person(role="readonly")) == {"jobs": []}


async def test_rearranging_own_downloads_keeps_everyone_elses_place_and_promotes_nothing(queued):
    repository, _engine, clients, ids, jobs = queued
    expected = [jobs["A1"], jobs["A2"], jobs["A3"]]
    answer = await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A1"], jobs["A2"]], "expected": expected})
    assert answer == {"jobs": [jobs["A3"], jobs["A1"], jobs["A2"]]}
    # The TASK's example: [A1, B1, A2, B2, A3] -> [A3, B1, A1, B2, A2]; B1 and B2 untouched.
    assert await _named_queue(repository, ids) == ["A3", "B1", "A1", "B2", "A2"]
    for name in ids:
        assert await repository.queue_promotion(ids[name]) is None, name
    # The same order again changes nothing.
    before = await repository.queue()
    await clients.reorder(_person(), {"order": answer["jobs"], "expected": answer["jobs"]})
    assert await repository.queue() == before


async def test_a_stale_or_foreign_order_is_refused_unchanged(queued):
    repository, _engine, clients, ids, jobs = queued
    expected = [jobs["A1"], jobs["A2"], jobs["A3"]]
    before = await repository.queue()
    bad = ({"order": [jobs["A2"], jobs["A1"]], "expected": expected},                      # not a rearrangement
           {"order": [jobs["A3"], jobs["A1"], jobs["A2"]], "expected": expected[::-1]},     # not the order shown
           {"order": [jobs["A3"], jobs["A1"], "job-other"], "expected": [jobs["A1"], jobs["A3"], "job-other"]},
           {"order": expected, "expected": expected, "extra": 1})
    codes = []
    for body in bad:
        with pytest.raises(ExternalRefused) as refused:
            await clients.reorder(_person(), body)
        codes.append(refused.value.code)
    assert codes == ["invalid_request", "queue_changed", "queue_changed", "invalid_request"]
    # Changed elsewhere since it was read (an operator move): refused, the browser reads again.
    await repository.commit_queue_move(ids["A2"], expected=before,
                                       proposed=tuple(ids[n] for n in ("A2", "A1", "B1", "B2", "A3")),
                                       promotions={}, events=())
    moved = await repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A1"], jobs["A2"]], "expected": expected})
    assert refused.value.code == "queue_changed" and await repository.queue() == moved
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["A2"], jobs["A1"], jobs["A3"]]


async def test_a_download_someone_else_also_needs_is_not_this_browsers_to_place(queued):
    repository, _engine, clients, ids, jobs = queued
    await _another_demand(ids["A2"])
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["A1"], jobs["A3"]]
    before = await repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A2"], jobs["A1"]],
                                          "expected": [jobs["A1"], jobs["A2"], jobs["A3"]]})
    assert refused.value.code == "queue_changed" and await repository.queue() == before


async def test_a_demand_arriving_after_the_decision_is_refused_at_the_commit(queued, monkeypatch):
    repository, _engine, clients, ids, jobs = queued
    commit, arrived = repository.commit_queue_move, []

    async def competing(*args, **kwargs):
        await _another_demand(ids["A3"])
        arrived.append(set(kwargs["demand_fence"]))
        return await commit(*args, **kwargs)

    monkeypatch.setattr(repository, "commit_queue_move", competing)
    before = await repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A1"], jobs["A2"]],
                                          "expected": [jobs["A1"], jobs["A2"], jobs["A3"]]})
    assert refused.value.code == "queue_changed" and arrived == [{ids["A1"], ids["A2"], ids["A3"]}]
    assert await repository.queue() == before


async def _promote(repository, ids, name):
    """The operator's standing promotion of ``name``, in place (as an operator move leaves it)."""
    queue = await repository.queue()
    await repository.commit_queue_move(ids[name], expected=queue, proposed=queue,
                                       promotions={ids[name]: {"restart": []}}, events=())


async def test_a_promoted_download_is_never_the_browsers_to_move_but_ordinary_rearrangement_below_it_stands(queued):
    """AUDIT-1.0.16 R1-2 (direct), narrowed (D-2): the person's own A1 holds the
    operator's promotion. It is not offered, and an order naming it is refused
    unchanged, at the edge and at the owner; the person's A2 and A3, both ranked
    below it and changing nothing that promotion does to anyone, still trade
    places, and the promotion stands."""
    repository, _engine, clients, ids, jobs = queued
    await _promote(repository, ids, "A1")
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["A2"], jobs["A3"]]
    before = await repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A2"], jobs["A1"], jobs["A3"]],
                                          "expected": [jobs["A1"], jobs["A2"], jobs["A3"]]})
    assert refused.value.code == "queue_changed" and await repository.queue() == before
    from transfers.manual_queue_move import rearrange_own
    fence = {ids[name]: frozenset({await _job_demand(jobs[name])}) for name in ("A1", "A2")}
    assert await rearrange_own(_engine, (ids["A2"], ids["A1"]), expected=(ids["A1"], ids["A2"]),
                               demand_fence=fence) is False
    assert await repository.queue() == before
    answer = await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A2"]], "expected": [jobs["A2"], jobs["A3"]]})
    assert answer == {"jobs": [jobs["A3"], jobs["A2"]]}
    assert await _named_queue(repository, ids) == ["A1", "B1", "A3", "B2", "A2"]
    assert await repository.queue_promotion(ids["A1"]) == {"restart": []}


async def test_places_above_every_promotion_stay_the_browsers_and_the_promotion_is_untouched(queued):
    """Another person's B2 holds the operator's promotion: the person's own A1
    and A2, both ranked above it, are still theirs to swap (A3, below it, is
    offered too); B2 keeps its place and its promotion."""
    repository, _engine, clients, ids, jobs = queued
    await _promote(repository, ids, "B2")
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["A1"], jobs["A2"], jobs["A3"]]
    answer = await clients.reorder(_person(), {"order": [jobs["A2"], jobs["A1"], jobs["A3"]],
                                               "expected": [jobs["A1"], jobs["A2"], jobs["A3"]]})
    assert answer == {"jobs": [jobs["A2"], jobs["A1"], jobs["A3"]]}
    assert await _named_queue(repository, ids) == ["A2", "B1", "A1", "B2", "A3"]
    assert await repository.queue_promotion(ids["B2"]) == {"restart": []}
    assert [await repository.queue_promotion(ids[name]) for name in ("A1", "A2", "A3", "B1")] == [None] * 4


async def test_rearranging_around_another_persons_promotion_never_makes_one_more_writer_yield(tmp_path, monkeypatch):
    """AUDIT-1.0.16 R1-2 (indirect, V1 3.6), on the real admission planner with
    real writers that yield resumably. Three slots, held by the person's own
    A1 and another person's X and Y; the operator promoted that person's P
    (paused, so it waits for nothing yet) above the person's own waiting A2:
    [A1, P, A2, X, Y]. Swapping A1 and A2 would rank a capacity-waiting
    download above P, so P would take one more slot when it resumes -- X's.
    The browser may not make that swap; when P resumes exactly the one writer
    the operator's promotion already displaced (Y) yields, and X keeps running."""
    import external.service as owner
    from test_v113_downloads_queue_priority import calls, queue_lab, running, tick
    from transfers.models import SubmissionDemand

    core = await queue_lab(tmp_path, monkeypatch, slots=3)
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    clients, ids = ExternalClients(core.application), {}

    async def send(name, source, account):
        transfer = await core.engine.submit((TransferRequest("spool", source, name=name),),
                                            demand=SubmissionDemand(account))
        ids[name] = transfer.id
        return transfer.id

    for name, source, account in (("A1", "one", "account-1"), ("X", "two", "account-2"),
                                  ("Y", "three", "account-2")):
        await send(name, source, account)
    await core.engine.tick()
    handles = {name: await running(core, ids[name], completed=10) for name in ("A1", "X", "Y")}
    await core.application.pause(await send("P", "four", "account-2"))
    await send("A2", "first", "account-1")
    await core.engine.tick()
    await core.repository.commit_queue_move(
        ids["P"], expected=await core.repository.queue(),
        proposed=tuple(ids[name] for name in ("A1", "P", "A2", "X", "Y")),
        promotions={ids["P"]: {"restart": []}}, events=())
    jobs = {name: await _job(ids[name]) for name in ("A1", "A2")}
    await tick(core)
    assert not any(handles[name].attempt_id in calls(core.spool, "cancel") for name in handles)

    assert (await clients.queue_order(_person()))["jobs"] == [jobs["A1"], jobs["A2"]]
    before = await core.repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A2"], jobs["A1"]], "expected": [jobs["A1"], jobs["A2"]]})
    assert refused.value.code == "queue_changed" and await core.repository.queue() == before

    await core.application.resume(ids["P"])
    await tick(core, 3)
    cancelled = calls(core.spool, "cancel")
    assert handles["Y"].attempt_id in cancelled
    assert handles["X"].attempt_id not in cancelled and handles["A1"].attempt_id not in cancelled
    assert await core.repository.queue_promotion(ids["P"]) == {"restart": []}


async def test_trading_places_below_a_promotion_that_would_make_another_persons_writer_yield_is_refused(tmp_path,
                                                                                                    monkeypatch):
    """D-2, the narrowed rule's discriminator below a promotion, on the real
    planner: two slots, held by another person's X and the person's own A;
    the operator promoted that person's P (paused) at the top: [P, B, X, A],
    the person's B waiting. As it stands, P takes A's slot (the lowest-ranked
    writer). Trading A and B ([P, A, X, B]) would leave X the lowest-ranked
    writer, so P would take X's slot instead: refused, unchanged. Trading
    nothing of anyone else's -- the same two transfers kept as they are -- stands."""
    import external.service as owner
    from test_v113_downloads_queue_priority import queue_lab, running
    from transfers.manual_queue_move import widens_promoted_displacement
    from transfers.models import SubmissionDemand

    core = await queue_lab(tmp_path, monkeypatch, slots=2)
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    clients, ids = ExternalClients(core.application), {}

    async def send(name, source, account):
        transfer = await core.engine.submit((TransferRequest("spool", source, name=name),),
                                            demand=SubmissionDemand(account))
        ids[name] = transfer.id

    for name, source, account in (("X", "one", "account-2"), ("A", "two", "account-1")):
        await send(name, source, account)
    await core.engine.tick()
    for name in ("X", "A"):
        await running(core, ids[name], completed=10)
    await send("P", "three", "account-2")
    await core.application.pause(ids["P"])
    await send("B", "four", "account-1")
    await core.repository.commit_queue_move(
        ids["P"], expected=await core.repository.queue(), proposed=tuple(ids[name] for name in ("P", "B", "X", "A")),
        promotions={ids["P"]: {"restart": []}}, events=())
    jobs = {name: await _job(ids[name]) for name in ("B", "A")}
    queue = await core.repository.queue()
    own = frozenset({ids["A"], ids["B"]})
    assert await widens_promoted_displacement(core.engine, queue, queue, own) is False
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("P", "A", "X", "B")), own) is True
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["B"], jobs["A"]]
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A"], jobs["B"]], "expected": [jobs["B"], jobs["A"]]})
    assert refused.value.code == "queue_changed" and await core.repository.queue() == queue


async def test_trading_a_one_file_download_for_a_three_file_one_across_a_promotion_is_refused(tmp_path, monkeypatch):
    """G9-R round 2 R2-1: a promotion's demand is counted per waiting artifact,
    as the planner counts it, never per transfer. Two slots held by another
    person's X and Y; the person's one-file S ranks above the promoted P, their
    three-file M below it: [S, P, M, X, Y]. Trading S and M keeps one own
    transfer above P but raises its waiting artifacts from 1 to 3 -- two more
    slots P's promotion would take from X and Y: refused, unchanged."""
    import external.service as owner
    from test_v113_downloads_queue_priority import queue_lab, running
    from transfers.manual_queue_move import widens_promoted_displacement
    from transfers.models import SubmissionDemand

    core = await queue_lab(tmp_path, monkeypatch, slots=2)
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    clients, ids = ExternalClients(core.application), {}

    async def send(name, sources, account):
        transfer = await core.engine.submit(tuple(TransferRequest("spool", source, name=f"{name}-{source}")
                                                  for source in sources), demand=SubmissionDemand(account))
        ids[name] = transfer.id

    await send("X", ("one",), "account-2")
    await send("Y", ("two",), "account-2")
    await core.engine.tick()
    for name in ("X", "Y"):
        await running(core, ids[name], completed=10)
    await send("S", ("three",), "account-1")
    await send("P", ("four",), "account-2")
    await core.application.pause(ids["P"])
    await send("M", ("first", "second", "third"), "account-1")
    await core.engine.tick()
    waiting = {name: sum(1 for artifact in await core.repository.artifacts(ids[name])
                         if artifact.state == "queued" and artifact.execution is None) for name in ("S", "M")}
    assert waiting == {"S": 1, "M": 3}
    await core.repository.commit_queue_move(
        ids["P"], expected=await core.repository.queue(),
        proposed=tuple(ids[name] for name in ("S", "P", "M", "X", "Y")),
        promotions={ids["P"]: {"restart": []}}, events=())
    queue = await core.repository.queue()
    own = frozenset({ids["S"], ids["M"]})
    assert await widens_promoted_displacement(core.engine, queue, queue, own) is False
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("M", "P", "S", "X", "Y")), own) is True
    jobs = {name: await _job(ids[name]) for name in ("S", "M")}
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["S"], jobs["M"]]
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["M"], jobs["S"]], "expected": [jobs["S"], jobs["M"]]})
    assert refused.value.code == "queue_changed" and await core.repository.queue() == queue


async def _promotion_lab(tmp_path, monkeypatch, plan, slots=3):
    """Two-account queue on the real planner: ``plan`` is (name, sources,
    account, "run" | "pause" | "wait") in submission order."""
    import external.service as owner
    from test_v113_downloads_queue_priority import queue_lab, running
    from transfers.models import SubmissionDemand
    core = await queue_lab(tmp_path, monkeypatch, slots=slots)
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    ids = {}
    for name, sources, account, what in plan:
        transfer = await core.engine.submit(tuple(TransferRequest("spool", source, name=f"{name}-{source}")
                                                  for source in sources), demand=SubmissionDemand(account))
        ids[name] = transfer.id
        if what == "pause":
            await core.application.pause(transfer.id)
        await core.engine.tick()
        if what == "run":
            await running(core, transfer.id, completed=10)
    return core, ids


async def test_an_own_finalizing_writer_moved_above_a_promotion_is_refused(tmp_path, monkeypatch):
    """Partial disposition N-1: a finalizing writer ranked below a promotion
    frees a slot the promotion counts on. Three slots held by the person's E
    (acquiring) and F (finalizing) and another person's X; that person's P is
    promoted (paused, so assumed to want its slot): [E, P, F, X]. Trading E and
    F moves the finalizing writer above P, so P would take X's slot: refused.
    No own waiting file moves and the yield order is the same, so neither the
    per-transfer nor the per-artifact count saw it."""
    from transfers.manual_queue_move import widens_promoted_displacement
    core, ids = await _promotion_lab(tmp_path, monkeypatch, (
        ("E", ("one",), "account-1", "run"), ("F", ("two",), "account-1", "run"),
        ("X", ("three",), "account-2", "run"), ("P", ("four",), "account-2", "pause")))
    await core.repository.commit_queue_move(
        ids["P"], expected=await core.repository.queue(), proposed=tuple(ids[name] for name in ("E", "P", "F", "X")),
        promotions={ids["P"]: {"restart": []}}, events=())
    present = core.repository.queue_writers

    async def finalizing_f():   # F's writer reports it is no longer acquiring (finalizing)
        return tuple({**writer, "progress": {**writer["progress"], "acquiring": False}}
                     if writer["transfer_id"] == ids["F"] else writer for writer in await present())
    monkeypatch.setattr(core.repository, "queue_writers", finalizing_f)
    queue, own = await core.repository.queue(), frozenset({ids["E"], ids["F"]})
    assert await widens_promoted_displacement(core.engine, queue, queue, own) is False
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("F", "P", "E", "X")), own) is True


async def test_a_paused_download_traded_for_one_waiting_for_a_slot_across_a_promotion_is_refused(tmp_path,
                                                                                               monkeypatch):
    """Partial disposition N-2: demand is the planner's own -- its
    capacity-only waiters -- never every queued file. The person's paused Q
    (two queued files) ranks above another person's promoted P, their R (one
    file, waiting only for a slot) below it; three slots held by that other
    person's X, Y, Z: [Q, P, R, X, Y, Z]. Trading Q and R lowers the queued
    files above P (2 -> 1) but raises the demand the planner acts on now
    (0 -> 1), and P would take Z's slot: refused."""
    from transfers.manual_queue_move import widens_promoted_displacement
    core, ids = await _promotion_lab(tmp_path, monkeypatch, (
        ("X", ("one",), "account-2", "run"), ("Y", ("two",), "account-2", "run"),
        ("Z", ("three",), "account-2", "run"), ("Q", ("first", "second"), "account-1", "pause"),
        ("P", ("four",), "account-2", "wait"), ("R", ("third",), "account-1", "wait")))
    await core.repository.commit_queue_move(
        ids["P"], expected=await core.repository.queue(),
        proposed=tuple(ids[name] for name in ("Q", "P", "R", "X", "Y", "Z")),
        promotions={ids["P"]: {"restart": []}}, events=())
    await core.application.pause(ids["P"])   # P holds the promotion but asks nothing this pass
    await core.engine.tick()
    blocked = set((await core.repository.artifact_transfers(core.engine.capacity_only_blocked_ids())).values())
    assert ids["R"] in blocked and ids["Q"] not in blocked
    queue, own = await core.repository.queue(), frozenset({ids["Q"], ids["R"]})
    assert await widens_promoted_displacement(core.engine, queue, queue, own) is False
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("R", "P", "Q", "X", "Y", "Z")), own) is True
    # N-9: the planner's capacity-only set is emptied at the start of every pass and
    # refilled as the walk proceeds; a reorder committed meanwhile is judged the same.
    monkeypatch.setattr(core.engine, "capacity_only_blocked_ids", lambda: frozenset())
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("R", "P", "Q", "X", "Y", "Z")), own) is True


async def test_with_two_promotions_only_rearrangement_leaving_every_promotions_inputs_unchanged_stands(
        tmp_path, monkeypatch):
    """Partial disposition N-10: promotions are judged as the planner walks them,
    in sequence, each with its own confirmed restarts. Another person's X and Y
    hold both slots; that person's P1 and P2 are promoted, with different
    confirmed restarts: [Q1, P1, Q2, Q3, P2, X, Y], Q1-Q3 the person's own,
    waiting. Trading Q1 and Q2 changes what P1 counts above it: refused,
    whatever runtime state the planner later finds. Trading Q2 and Q3, inside
    the same stretch, changes nothing any promotion reads: it stands, through
    the browser's own reorder."""
    from test_v113_downloads_queue_priority import writer
    from transfers.manual_queue_move import widens_promoted_displacement
    core, ids = await _promotion_lab(tmp_path, monkeypatch, (
        ("X", ("one",), "account-2", "run"), ("Y", ("two",), "account-2", "run"),
        ("Q1", ("three",), "account-1", "wait"), ("Q2", ("four",), "account-1", "wait"),
        ("Q3", ("first",), "account-1", "wait"), ("P1", ("second",), "account-2", "pause"),
        ("P2", ("third",), "account-2", "pause")), slots=2)
    y_attempt = (await writer(core, ids["Y"])).attempt_id
    await core.repository.commit_queue_move(
        ids["P1"], expected=await core.repository.queue(),
        proposed=tuple(ids[name] for name in ("Q1", "P1", "Q2", "Q3", "P2", "X", "Y")),
        promotions={ids["P1"]: {"restart": []}, ids["P2"]: {"restart": [y_attempt]}}, events=())
    queue, own = await core.repository.queue(), frozenset({ids["Q1"], ids["Q2"], ids["Q3"]})
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("Q2", "P1", "Q1", "Q3", "P2", "X", "Y")), own) is True
    assert await widens_promoted_displacement(
        core.engine, queue, tuple(ids[name] for name in ("Q1", "P1", "Q3", "Q2", "P2", "X", "Y")), own) is False
    clients = ExternalClients(core.application)
    jobs = {name: await _job(ids[name]) for name in ("Q1", "Q2", "Q3")}
    assert (await clients.queue_order(_person()))["jobs"] == [jobs["Q1"], jobs["Q2"], jobs["Q3"]]
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["Q2"], jobs["Q1"], jobs["Q3"]],
                                          "expected": [jobs["Q1"], jobs["Q2"], jobs["Q3"]]})
    assert refused.value.code == "queue_changed" and await core.repository.queue() == queue
    assert await clients.reorder(_person(), {"order": [jobs["Q1"], jobs["Q3"], jobs["Q2"]],
                                             "expected": [jobs["Q1"], jobs["Q2"], jobs["Q3"]]}) \
        == {"jobs": [jobs["Q1"], jobs["Q3"], jobs["Q2"]]}
    assert await core.repository.queue_promotion(ids["P2"]) == {"restart": [y_attempt]}


# ── through the browser routes, as a connected browser reaches them ─────────

async def test_through_the_routes_the_session_offers_both_and_another_browser_reaches_neither(base, monkeypatch):
    import httpx
    import main
    from application.service import ApplicationService
    from auth import accounts
    repository, registry, engine, _now = base
    registry.register_provider(AuthParcelProvider())
    registry.register_executor(MemoryExecutor(repository.authorize_execution))
    service = ApplicationService(engine)
    monkeypatch.setitem(main.app.state._state, "application", service)
    una = await accounts.create_local_account("una", "correct horse battery staple", role="user")
    (una_token, una_raw), (_other, other_raw) = (await accounts.issue_browser_token(una.id, "Una's Firefox"),
                                                 await accounts.issue_browser_token(una.id, "Una's other Firefox"))
    transfer = await engine.submit((TransferRequest("auth-parcel", SOURCE, name="parcel.bin"),),
                                   demand=SubmissionDemand(una.id))
    await engine.tick()
    job = await _job(transfer.id, client=str(una_token["id"]), account=una.id)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
                               base_url="http://127.0.0.1")

    async def call(method, path, raw, **kwargs):
        response = await client.request(method, path, headers={"Origin": FIREFOX, "Authorization": f"Bearer {raw}"},
                                        **kwargs)
        return response.status_code, response.text

    try:
        status, session = await call("GET", "/api/browser/v1/session", una_raw)
        capabilities = json.loads(session)["capabilities"]
        assert status == 200 and capabilities["input"] == 1 and capabilities["queue_order"] == 1
        path = f"/api/browser/v1/jobs/{job}/input"
        status, body = await call("GET", path, una_raw)
        view = json.loads(body)
        assert status == 200 and view["decidable"] is True
        answer = _answer(view["challenge"], username=USER, password=SECRET)
        # The same person's other browser: no such job, nothing received.
        assert (await call("GET", path, other_raw))[0] == 404
        status, body = await call("POST", path, other_raw, json=answer)
        assert status == 404 and SECRET not in body
        assert (await call("GET", "/api/browser/v1/queue", other_raw))[1] == '{"jobs":[]}'
        # Malformed bodies are refused without a submitted value in the answer.
        for raw in (b'{"password": "' + SECRET.encode() + b'"', b'["' + SECRET.encode() + b'"]',
                    json.dumps({**answer, "unknown": SECRET}).encode()):
            status, body = await call("POST", path, una_raw, content=raw)
            assert status in {400, 422} and SECRET not in body, body
        assert not await engine.inputs.has(await engine.challenges.current(transfer.id))
        # The positive control: this browser's own answer, accepted (receipt only).
        status, body = await call("POST", path, una_raw, json=answer)
        assert status == 200 and json.loads(body) == {"accepted": True} and SECRET not in body
        await engine.tick()
        assert json.loads((await call("GET", path, una_raw))[1]) == {"awaiting": False}
        # The queue: its own download, then refused unchanged for a stale order.
        status, body = await call("GET", "/api/browser/v1/queue", una_raw)
        assert status == 200 and json.loads(body) == {"jobs": [job]}
        status, body = await call("POST", "/api/browser/v1/queue", una_raw, json={"order": ["job-not-shown"], "expected": ["job-not-shown"]})
        assert status == 409 and json.loads(body)["detail"]["code"] == "queue_changed"
    finally:
        await client.aclose()


# ── WS2 candidate 2 (Gate 9 WS2-F1/F3): the authority travels with the answer ─

async def test_a_demand_arriving_after_the_broker_received_the_answer_stops_it_at_consumption(asking, monkeypatch):
    """WS2-F1: the answer is accepted while the browser's demand is the transfer's one; another
    request joins before any continuation consumes it. The continuation never sees it, nothing of it
    is retained, and the question stays current -- the application may still answer it."""
    from test_input_required_lifecycle import AuthParcelProvider as provider_type
    repository, engine, clients, transfer_id, job = asking
    continued = []
    original = provider_type.resolve_with_input

    async def counted(self, request, submitted):
        continued.append(submitted.method)
        return await original(self, request, submitted)

    monkeypatch.setattr(provider_type, "resolve_with_input", counted)
    challenge = (await clients.input(_person(), job))["challenge"]
    assert await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET)) \
        == {"accepted": True}
    current = await engine.challenges.current(transfer_id)
    assert await engine.inputs.authority(current) == (True, frozenset({await _job_demand(job)}))
    await _another_demand(transfer_id)
    await engine.tick()
    assert continued == []
    assert not await engine.inputs.has(current)
    assert not _lineage_held(engine, transfer_id)
    assert (await repository.get(transfer_id)).state == TransferState.INPUT_REQUIRED
    still = await engine.challenges.current(transfer_id)
    assert (still.id, still.generation) == (current.id, current.generation)
    # The application's own authority is untouched: its answer continues the transfer.
    await engine.submit_input(transfer_id, still.id, "username_password", {"username": USER, "password": SECRET})
    await engine.tick()
    assert len(continued) == 1 and (await repository.get(transfer_id)).state == TransferState.TRANSFERRING


async def test_the_originating_demand_withdrawn_before_consumption_destroys_the_answer_at_the_common_owner(asking):
    """WS2-F1/F3: ``_take_input`` -- the one consumer of the provider, evidence and executor
    continuations -- takes a browser's answer only while its demand is exactly the outstanding one;
    withdrawn (the empty set, which a subset check accepted), the answer is destroyed unused."""
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    current = await engine.challenges.current(transfer_id)
    # No consumer takes a fenced answer without verifying its authority: an unconditional take leaves it.
    assert await engine.inputs.take(current) is None and await engine.inputs.has(current)
    await _withdraw_only(await _job_demand(job))
    assert await engine._take_input(current, current.request_id, None, await _address(engine, current)) is None
    assert not await engine.inputs.has(current)
    assert not _lineage_held(engine, transfer_id)


async def test_no_demand_can_commit_between_the_consumers_check_and_its_take(asking, monkeypatch):
    """WS2-F1 ordering: the authority is checked and the answer taken inside one write transaction,
    so a demand write at that moment cannot commit (it would follow, after the answer was taken)."""
    import sqlite3
    import aiosqlite
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    current = await engine.challenges.current(transfer_id)
    take, blocked = engine.inputs.take, []

    async def racing_take(*args, **kwargs):
        async with aiosqlite.connect(database.DB_PATH, timeout=0) as other:
            try:
                await other.execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at) "
                                    "VALUES(?,?,?,?,?)", ("late-" + uuid.uuid4().hex, transfer_id, "account-2",
                                                          "submission", time.time()))
                await other.commit()
            except sqlite3.OperationalError as error:
                blocked.append("locked" in str(error))
        return await take(*args, **kwargs)

    monkeypatch.setattr(engine.inputs, "take", racing_take)
    assert await engine._take_input(current, current.request_id, None, await _address(engine, current)) is not None
    assert blocked == [True]


async def test_the_originating_demand_withdrawn_after_the_decision_is_refused_before_the_broker(asking, monkeypatch):
    """WS2-F3: decided while the job's demand was the one; withdrawn before the input command."""
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    submit, demand = clients.application.submit_input, await _job_demand(job)

    async def withdrawn_first(transfer, **kwargs):
        await _withdraw_only(demand)
        return await submit(transfer, **kwargs)

    monkeypatch.setattr(clients.application, "submit_input", withdrawn_first)
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    assert refused.value.code == "input_not_accepted"
    assert not await engine.inputs.has(await engine.challenges.current(transfer_id))


async def test_a_download_withdrawn_after_the_decision_is_not_moved(queued, monkeypatch):
    """WS2-F3: the queue commit holds only while each moved download's demand is still exactly its own."""
    repository, _engine, clients, ids, jobs = queued
    commit, demand = repository.commit_queue_move, await _job_demand(jobs["A3"])

    async def withdrawn_first(*args, **kwargs):
        await _withdraw_only(demand)
        return await commit(*args, **kwargs)

    monkeypatch.setattr(repository, "commit_queue_move", withdrawn_first)
    before = await repository.queue()
    with pytest.raises(ExternalRefused) as refused:
        await clients.reorder(_person(), {"order": [jobs["A3"], jobs["A1"], jobs["A2"]],
                                          "expected": [jobs["A1"], jobs["A2"], jobs["A3"]]})
    assert refused.value.code == "queue_changed" and await repository.queue() == before


async def test_an_answer_is_consumed_only_for_the_recipient_it_was_accepted_for(asking):
    """AUDIT-1.0.16 R2-2 / D-R1: the broker retains the recipient the answer was accepted for
    (``challenge_recipient`` at ``submit_input``); a consumer about to deliver it anywhere else
    destroys it unused at the consumption boundary -- never lineage material -- and the question
    stays current. Its own recipient's consumer takes it (the test above)."""
    _repository, engine, clients, transfer_id, job = asking
    challenge = (await clients.input(_person(), job))["challenge"]
    assert challenge["recipient"]
    await clients.answer_input(_person(), job, _answer(challenge, username=USER, password=SECRET))
    current = await engine.challenges.current(transfer_id)
    assert await engine._take_input(current, current.request_id, None,
                                    "https://substituted.invalid/file.bin") is None
    assert not await engine.inputs.has(current)
    assert not _lineage_held(engine, transfer_id)
    still = await engine.challenges.current(transfer_id)
    assert (still.id, still.generation) == (current.id, current.generation)
