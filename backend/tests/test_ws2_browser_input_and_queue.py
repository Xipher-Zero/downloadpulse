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


@pytest_asyncio.fixture
async def asking(base, monkeypatch):
    """A download sent by account-1's browser that DownloadPulse holds at a sign-in."""
    from application.service import ApplicationService
    from auth import accounts
    repository, registry, engine, _now = base
    registry.register_provider(AuthParcelProvider())
    executor = MemoryExecutor(repository.authorize_execution)
    registry.register_executor(executor)
    transfer = await engine.submit((TransferRequest("auth-parcel", "opaque-source", name="parcel.bin"),),
                                   demand=SubmissionDemand("account-1"))
    await engine.tick()
    assert (await repository.get(transfer.id)).state == TransferState.INPUT_REQUIRED
    service = ApplicationService(engine)
    monkeypatch.setattr(accounts, "owned_account_ids", _same_account)
    import external.service as owner
    monkeypatch.setattr(owner, "owned_account_ids", _same_account)
    return repository, engine, ExternalClients(service), transfer.id, await _job(transfer.id)


async def _same_account(account_id):
    return [account_id]


def _answer(challenge, **values):
    return {"challenge_id": challenge["id"], "generation": challenge["generation"], "method": "username_password",
            **values}


# ── WS2.1 at the owner ───────────────────────────────────────────────────────

async def test_the_browser_sees_the_applications_own_question_and_its_answer_continues_the_same_transfer(asking):
    from transfers.input_required import public_challenge
    repository, engine, clients, transfer_id, job = asking
    view = await clients.input(_person(), job)
    assert view["awaiting"] is True and view["decidable"] is True
    # The same public descriptor the application's Downloads read model carries, nothing more.
    assert view["challenge"] == public_challenge(await engine.challenges.current(transfer_id))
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


async def test_a_download_someone_else_also_needs_is_answered_only_in_downloadpulse(asking):
    _repository, engine, clients, transfer_id, job = asking
    await _another_demand(transfer_id)
    # Nothing of the question is shown: only that it is answered in DownloadPulse.
    assert await clients.input(_person(), job) == {"awaiting": True, "decidable": False}
    challenge = await engine.challenges.current(transfer_id)
    with pytest.raises(ExternalRefused) as refused:
        await clients.answer_input(_person(role="admin"), job, {"challenge_id": challenge.id,
                                   "generation": challenge.generation, "method": "username_password",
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
    transfer = await engine.submit((TransferRequest("auth-parcel", "opaque-source", name="parcel.bin"),),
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
    assert await engine._take_input(current, current.request_id, None) is None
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
    assert await engine._take_input(current, current.request_id, None) is not None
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
