"""AUDIT-1.0.16 AC-01 (G9-R F4/F5): the sealed routes' refusals, each beside a
positive control, with a fresh single-use nonce -- so a refusal is the epoch's,
the restart's or the plaintext rule's, never an already-consumed nonce's.

Nothing refused reaches the application: the spy below stands for
``ExternalClients``, whose ``answer_input`` is the only way to the input broker
(R2-5: a sealed answer under a superseded epoch inserts nothing).
"""
from __future__ import annotations

import asyncio
import json
import secrets
from types import SimpleNamespace

import pytest

from api import browser_routes as routes
from auth import browser_trust as trust
from core.display_errors import DisplayError

ORIGIN = "http://127.0.0.1:18095"
TOKEN = "tok_" + "a" * 18


class _Request:
    def __init__(self, path: str, nonce: str, raw: bytes = b""):
        self.method, self.url = "POST", SimpleNamespace(path=path)
        self.scope = {"raw_path": path.encode()}
        self.headers = {"x-dp-nonce": nonce}
        self.state = SimpleNamespace(principal=SimpleNamespace(credential_id=TOKEN, account_id="acct-1"))
        self._raw = raw

    async def body(self) -> bytes:
        return self._raw


class _Spy:
    calls: list = []
    MAX_INPUT_BYTES = 64 * 1024

    def __init__(self, _application):
        pass

    async def answer_input(self, principal, job_id, body):
        _Spy.calls.append(("answer_input", job_id))
        return {"accepted": True}

    async def submit(self, principal, body):
        _Spy.calls.append(("submit", sorted(body)))
        return {"id": "job-1"}, True

    async def links_intent(self, principal, body):
        _Spy.calls.append(("links_intent", list(body["links"])))
        return {"members": len(body["links"]), "scoped": [], "collections": [], "asked": body["links"][0]}


@pytest.fixture
def held(monkeypatch):
    """DownloadPulse holding this connection's trust at ``held["epoch"]`` (an upgrade moves it)."""
    state = {"epoch": trust.identifier(), "root": secrets.token_bytes(32)}

    async def secured(request):
        return routes.Secured(request, TOKEN, state["epoch"], state["root"], ORIGIN)

    monkeypatch.setattr(routes, "_secured", secured)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    monkeypatch.setattr(trust, "nonces", trust.NonceStore())
    _Spy.calls = []
    return state


def _sealed(root: bytes, epoch: str, nonce: str, op: str, path: str, plaintext: dict, resource: str = "") -> dict:
    aad = trust.seal_aad(op, ORIGIN, TOKEN, epoch, nonce, f"POST {path}", resource)
    envelope = {"v": 1, "epoch": epoch, "nonce": nonce, **trust.seal(root, json.dumps(plaintext).encode(), aad)}
    return {"sealed": {**envelope, **({"resource": resource} if resource else {})}}


async def _answer(job: str, nonce: str, body: dict):
    path = f"/api/browser/v1/jobs/{job}/input"
    return await routes.answer_browser_job_input(job, _Request(path, nonce, json.dumps(body).encode()), None)


def _input(state, nonce: str, *, root=None, epoch=None) -> dict:
    answer = {"challenge_id": "ch-1", "generation": 3, "binding": "b", "method": "password", "password": "pw"}
    return _sealed(root or state["root"], epoch or state["epoch"], nonce, "jobs.input",
                   "/api/browser/v1/jobs/job-1/input", answer, "ch-1|3")


def test_a_sealed_answer_under_a_superseded_epoch_reaches_no_broker_even_with_a_fresh_nonce(held):
    old_root, old_epoch = held["root"], held["epoch"]
    control = trust.nonces.issue(TOKEN, old_epoch)
    asyncio.run(_answer("job-1", control, _input(held, control)))
    assert _Spy.calls == [("answer_input", "job-1")]                              # positive control

    # An upgrade: DownloadPulse now holds a new epoch and root.
    held["epoch"], held["root"] = trust.identifier(), secrets.token_bytes(32)
    _Spy.calls = []
    # Sealed as before (old root, old epoch) with a nonce never used: refused by the epoch.
    fresh = trust.nonces.issue(TOKEN, held["epoch"])
    with pytest.raises(DisplayError):
        asyncio.run(_answer("job-1", fresh, _input(held, fresh, root=old_root, epoch=old_epoch)))
    # The old root under the new epoch's name, a fresh nonce: refused by the AEAD.
    fresh = trust.nonces.issue(TOKEN, held["epoch"])
    with pytest.raises(DisplayError):
        asyncio.run(_answer("job-1", fresh, _input(held, fresh, root=old_root)))
    assert _Spy.calls == []                                                       # no broker insertion


def test_an_envelope_sealed_before_a_restart_is_refused_after_it_and_opens_without_one(held):
    nonce = trust.nonces.issue(TOKEN, held["epoch"])
    body = _input(held, nonce)
    trust.nonces = trust.NonceStore()                                              # the restart
    with pytest.raises(DisplayError):
        asyncio.run(_answer("job-1", nonce, body))
    assert _Spy.calls == []
    # Control: the same kind of envelope, never consumed, opens without a restart.
    again = trust.nonces.issue(TOKEN, held["epoch"])
    asyncio.run(_answer("job-1", again, _input(held, again)))
    assert _Spy.calls == [("answer_input", "job-1")]


def test_a_secured_connections_plaintext_submission_is_409_sealed_required_and_its_sealed_one_is_taken(held):
    path, plain = "/api/browser/v1/jobs", {"links": ["https://files.example/a.zip"], "cookies": []}
    nonce = trust.nonces.issue(TOKEN, held["epoch"])
    with pytest.raises(DisplayError) as refused:
        asyncio.run(routes.submit_browser_job(_Request(path, nonce), dict(plain), None))
    assert refused.value.status_code == 409 and refused.value.code == "browser.trust.sealed_required"
    assert _Spy.calls == []
    nonce = trust.nonces.issue(TOKEN, held["epoch"])
    sealed = _sealed(held["root"], held["epoch"], nonce, "jobs.submit", path, plain)
    answered = asyncio.run(routes.submit_browser_job(_Request(path, nonce), sealed, None))
    assert _Spy.calls == [("submit", ["cookies", "links"])]
    assert set(json.loads(answered.body)) == {"payload", "auth"}                  # authenticated receipt


def _mac_ok(held, kind, path, bound, answered) -> bool:
    body = json.loads(answered.body)
    return body["auth"] == {"v": 1, "epoch": held["epoch"], "mac": trust.answer_mac(
        held["root"], kind, ORIGIN, TOKEN, held["epoch"], bound, f"POST {path}", body["payload"])}


def test_the_links_intent_answer_is_authenticated_to_that_very_request(held):
    """LI-A: bound to the request's own nonce AND the issued nonce its seal named, so the
    answer to one sealed request never verifies for another spliced under its header."""
    path = "/api/browser/v1/links/intent"
    own1, own2 = trust.identifier(), trust.identifier()
    issued1, issued2 = trust.nonces.issue(TOKEN, held["epoch"]), trust.nonces.issue(TOKEN, held["epoch"])
    body1 = _sealed(held["root"], held["epoch"], issued1, "links.intent", path, {"links": ["https://a.example/1"]})
    body2 = _sealed(held["root"], held["epoch"], issued2, "links.intent", path, {"links": ["https://b.example/2"]})
    answered = asyncio.run(routes.browser_links_intent(_Request(path, own1), body1, None))
    assert set(json.loads(answered.body)) == {"payload", "auth"}
    assert json.loads(json.loads(answered.body)["payload"])["asked"] == "https://a.example/1"
    assert _mac_ok(held, "links.intent-answer", path, f"{own1}.{issued1}", answered)        # the control
    assert not _mac_ok(held, "links.intent-answer", path, own1, answered)                  # never the header alone
    assert not _mac_ok(held, "jobs.submit-receipt", path, f"{own1}.{issued1}", answered)   # nor another kind
    # Spliced: request 2's sealed body sent under request 1's own nonce. Its answer does not
    # verify for request 1 (which expects its own issued nonce), so the extension never takes it.
    spliced = asyncio.run(routes.browser_links_intent(_Request(path, own1), body2, None))
    assert not _mac_ok(held, "links.intent-answer", path, f"{own1}.{issued1}", spliced)
    assert _mac_ok(held, "links.intent-answer", path, f"{own1}.{issued2}", spliced)
    del own2


def test_an_unsecured_connections_links_intent_is_answered_as_before(monkeypatch):
    async def unsecured(_request):
        return None

    monkeypatch.setattr(routes, "_secured", unsecured)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []
    answered = asyncio.run(routes.browser_links_intent(
        _Request("/api/browser/v1/links/intent", trust.identifier()), {"links": ["https://a.example/1"]}, None))
    assert answered == {"members": 1, "scoped": [], "collections": [], "asked": "https://a.example/1"}


def test_the_submit_receipt_is_bound_to_its_seal_too(held):
    path, plain = "/api/browser/v1/jobs", {"links": ["https://files.example/a.zip"]}
    own, issued = trust.identifier(), trust.nonces.issue(TOKEN, held["epoch"])
    answered = asyncio.run(routes.submit_browser_job(
        _Request(path, own), _sealed(held["root"], held["epoch"], issued, "jobs.submit", path, plain), None))
    assert _mac_ok(held, "jobs.submit-receipt", path, f"{own}.{issued}", answered)
    assert not _mac_ok(held, "jobs.submit-receipt", path, own, answered)


@pytest.mark.parametrize("route", ["submit", "intent", "nonce", "input-question", "input-answer"])
def test_a_secured_connection_whose_key_is_unavailable_is_refused_never_taken_as_unsecured(monkeypatch, route):
    """B2: a connection once secured whose key cannot be recovered (a restored backup, or no
    readable wrapping key) is refused everything sensitive -- plaintext too -- never unsecured."""
    from auth import accounts

    async def unavailable(_token_id):
        raise trust.TrustUnavailable()

    monkeypatch.setattr(accounts, "browser_trust", unavailable)
    monkeypatch.setattr(routes, "trust_origin", lambda: ORIGIN)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []
    plain = {"links": ["https://files.example/a.zip"], "cookies": [{"name": "s", "value": "v"}]}
    calls = {"submit": lambda: routes.submit_browser_job(_Request("/api/browser/v1/jobs", trust.identifier()),
                                                         dict(plain), None),
             "intent": lambda: routes.browser_links_intent(_Request("/api/browser/v1/links/intent",
                                                                    trust.identifier()), dict(plain), None),
             "nonce": lambda: routes.browser_trust_nonce(_Request("/api/browser/v1/trust/nonce", trust.identifier())),
             "input-question": lambda: routes.get_browser_job_input(
                 "job-1", _Request("/api/browser/v1/jobs/job-1/input", trust.identifier()), None),
             "input-answer": lambda: routes.answer_browser_job_input(
                 "job-1", _Request("/api/browser/v1/jobs/job-1/input", trust.identifier(),
                                   json.dumps(plain).encode()), None)}
    with pytest.raises(DisplayError) as refused:
        asyncio.run(calls[route]())
    assert refused.value.status_code == 409 and refused.value.code == "browser.trust.lost"
    assert _Spy.calls == []


def test_a_moments_failure_to_read_the_key_is_503_busy_never_lost_or_unsecured(monkeypatch):
    """G9 corrective review F-3: TrustBusy refuses as "try again" (503), never as trust lost."""
    from auth import accounts

    async def busy(_token_id):
        raise trust.TrustBusy()

    monkeypatch.setattr(accounts, "browser_trust", busy)
    monkeypatch.setattr(routes, "trust_origin", lambda: ORIGIN)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []
    with pytest.raises(DisplayError) as refused:
        asyncio.run(routes.submit_browser_job(_Request("/api/browser/v1/jobs", trust.identifier()),
                                              {"links": ["https://files.example/a.zip"]}, None))
    assert refused.value.status_code == 503 and refused.value.code == "browser.trust.busy"
    assert _Spy.calls == []


def test_a_mac_that_is_not_ascii_ends_the_exchange_as_a_wrong_one(monkeypatch):
    """G9-R F7: compare_digest raises on non-ASCII text; the shape check comes first."""
    key_id = "x25519:" + "d" * 22
    monkeypatch.setattr(trust, "key_macs", lambda agreement, start: {"mac": {key_id: "A" * 43}, "keys": "A" * 43})
    assert trust.verify_key_macs(object(), {"mac": {key_id: "\u00e9" * 43}, "keys": "A" * 43}, start=True) is False
    assert trust.verify_key_macs(object(), {"mac": {key_id: "A" * 43}, "keys": "\u00e9" * 43}, start=True) is False
    assert trust.verify_key_macs(object(), {"mac": {key_id: "A" * 43}, "keys": "A" * 43}, start=True) is True


@pytest.mark.parametrize("installation", ["desktop-local-port-stopped", "server"])
@pytest.mark.parametrize("route", ["submit", "intent", "nonce", "input-question", "input-answer"])
def test_a_secured_connection_with_no_local_port_origin_is_never_taken_as_unsecured(monkeypatch, route, installation):
    """Release review V-6: with no Local Port origin (it stopped while the request was under way,
    or a desktop backup restored into a server installation), a secured connection is refused --
    503 busy on the desktop, 409 trust lost on a server -- and nothing is dispatched; never
    handled as an unsecured connection's plaintext request."""
    from auth import accounts
    from core import config

    async def secured(_token_id):
        return "epoch-1", bytes(32)

    monkeypatch.setattr(accounts, "browser_trust", secured)
    monkeypatch.setattr(routes, "trust_origin", lambda: None)
    monkeypatch.setattr(config, "desktop_installation", lambda: installation != "server")
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []
    plain = {"links": ["https://files.example/a.zip"]}
    calls = {"submit": lambda: routes.submit_browser_job(_Request("/api/browser/v1/jobs", trust.identifier()), plain, None),
             "intent": lambda: routes.browser_links_intent(_Request("/api/browser/v1/links/intent", trust.identifier()),
                                                           {"links": ["https://files.example/a.zip"]}, None),
             "nonce": lambda: routes.browser_trust_nonce(_Request("/api/browser/v1/trust/nonce", trust.identifier())),
             "input-question": lambda: routes.get_browser_job_input(
                 "job-1", _Request("/api/browser/v1/jobs/job-1/input", trust.identifier()), None),
             "input-answer": lambda: routes.answer_browser_job_input(
                 "job-1", _Request("/api/browser/v1/jobs/job-1/input", trust.identifier(),
                                   json.dumps(plain).encode()), None)}
    with pytest.raises(DisplayError) as refused:
        asyncio.run(calls[route]())
    expected = (503, "browser.trust.busy") if installation != "server" else (409, "browser.trust.lost")
    assert (refused.value.status_code, refused.value.code) == expected
    assert _Spy.calls == []


def test_an_unsecured_connection_with_no_local_port_origin_is_unchanged(monkeypatch):
    """The V-6 control: a connection never secured is still served plainly where no origin exists."""
    from auth import accounts

    async def unsecured(_token_id):
        return None

    monkeypatch.setattr(accounts, "browser_trust", unsecured)
    monkeypatch.setattr(routes, "trust_origin", lambda: None)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []
    asyncio.run(routes.submit_browser_job(_Request("/api/browser/v1/jobs", trust.identifier()),
                                          {"links": ["https://files.example/a.zip"]}, None))
    assert len(_Spy.calls) == 1


# ── D-T4 (core 1.0.20): DownloadPulse on this computer takes cookies only over a secured connection ──

WITH_COOKIES = {"links": ["https://files.example/a.zip"], "cookies": [{"name": "s", "value": "v"}]}


@pytest.fixture
def unsecured(monkeypatch):
    from auth import accounts

    async def none(_token_id):
        return None

    monkeypatch.setattr(accounts, "browser_trust", none)
    monkeypatch.setattr(routes, "ExternalClients", _Spy)
    _Spy.calls = []


@pytest.mark.parametrize("local_port", [ORIGIN, None])
def test_the_desktop_app_admits_nothing_that_brings_cookies_in_the_clear(monkeypatch, unsecured, local_port):
    from core import config

    monkeypatch.setattr(config, "desktop_installation", lambda: True)
    monkeypatch.setattr(routes, "trust_origin", lambda: local_port)
    submit = lambda body: asyncio.run(routes.submit_browser_job(                 # noqa: E731
        _Request("/api/browser/v1/jobs", trust.identifier()), dict(body), None))
    for cookies in (WITH_COOKIES["cookies"], "s=v", {"s": "v"}):
        with pytest.raises(DisplayError) as refused:
            submit({**WITH_COOKIES, "cookies": cookies})
        assert (refused.value.status_code, refused.value.code) == (409, "browser.trust.not_secured")
        assert "v" not in str(refused.value.params or "") and _Spy.calls == []
    # The same extension's ordinary use goes on: the link alone, or with an empty list.
    submit({"links": WITH_COOKIES["links"], "referrer": "https://files.example/"})
    submit({"links": WITH_COOKIES["links"], "cookies": []})
    assert [call[0] for call in _Spy.calls] == ["submit", "submit"]


def test_a_server_installation_takes_them_as_before(monkeypatch, unsecured):
    """Reached over HTTPS it does not see itself, it can secure no connection: not the one D-T4 ends."""
    from core import config

    monkeypatch.setattr(config, "desktop_installation", lambda: False)
    monkeypatch.setattr(routes, "trust_origin", lambda: None)
    asyncio.run(routes.submit_browser_job(_Request("/api/browser/v1/jobs", trust.identifier()), dict(WITH_COOKIES), None))
    assert _Spy.calls == [("submit", ["cookies", "links"])]


def test_the_desktop_app_takes_a_secured_connections_sealed_cookies(monkeypatch, held):
    from core import config

    monkeypatch.setattr(config, "desktop_installation", lambda: True)
    path, nonce = "/api/browser/v1/jobs", trust.nonces.issue(TOKEN, held["epoch"])
    sealed = _sealed(held["root"], held["epoch"], nonce, "jobs.submit", path, dict(WITH_COOKIES))
    asyncio.run(routes.submit_browser_job(_Request(path, nonce), sealed, None))
    assert _Spy.calls == [("submit", ["cookies", "links"])]


@pytest.mark.parametrize("desktop, trusted, offered", [
    (True, None, False), (True, trust.TrustUnavailable, False), (True, ("epoch-1", bytes(32)), True),
    (True, trust.TrustBusy, True), (False, None, True)])
def test_cookies_are_offered_only_where_they_are_taken(monkeypatch, desktop, trusted, offered):
    """An extension is told before it sends: an older one then sends the link without them, and says so."""
    from auth import accounts
    from core import config
    from services import account_appearance

    async def answers(value):
        if isinstance(value, type):
            raise value()
        return value

    monkeypatch.setattr(config, "desktop_installation", lambda: desktop)
    monkeypatch.setattr(routes, "trust_origin", lambda: ORIGIN if desktop else None)
    monkeypatch.setattr(accounts, "browser_trust", lambda _token: answers(trusted))
    monkeypatch.setattr(accounts, "list_tokens", lambda _account: answers([]))
    monkeypatch.setattr(accounts, "account_correspondence", lambda _account: answers("c" * 22))
    monkeypatch.setattr(account_appearance, "load", lambda _account: answers({}))
    request = _Request("/api/browser/v1/session", None)
    request.state.principal = SimpleNamespace(account_id="una", credential_id=TOKEN, display_name="Una")
    capabilities = asyncio.run(routes.browser_session(request, None))["capabilities"]
    assert ("cookies" in capabilities) is offered and "referrer" in capabilities
