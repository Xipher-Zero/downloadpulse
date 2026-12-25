"""Browser pairing, connected browsers and the browser-client API over HTTP.

Three audiences, each fenced by ``auth.permissions``:

- a browser extension with no credential yet: start and poll a pairing
  (``PUBLIC``; the poll's secret device code is the proof); and a connected
  extension asking this server to prove it is the one that issued its token,
  before it sends that token (``PUBLIC``: the proof is the answer);
- a signed-in person: approve or deny a pairing for their OWN account, and
  list or disconnect their own browsers (``BROWSERS_OWN``);
- a browser token: the browser-client API (``BROWSER_CLIENT``, the only
  capability a browser token holds). Its first route proves a pairing worked
  and names the protocol the server speaks; the browser adapter extends it.

The extension's requests carry its own origin; ``auth.middleware``
admits extension origins under ``/api/browser/v1/`` only. The person-facing
routes live under ``/api/account/`` and keep every ordinary protection
(session, CSRF, same-origin).
"""
from __future__ import annotations

import json as _json
import re
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from auth import accounts
from auth import browser_trust as trust
from auth.accounts import TOKEN_KIND_BROWSER, AccountRefused
from auth.browser_pairing import (
    PAIRING_SECONDS, POLL_INTERVAL_SECONDS, PairingRefused, pairing_store,
)
from auth.manager import peer_key
from auth.throttle import DualWindowRateLimiter
from application.dependencies import get_application
from application.service import ApplicationService
from api.external_routes import _call
from core.display_errors import DisplayError, refusal
from external.service import BROWSER_SOURCE_KINDS, RESOURCE_NAMING_VERSION, ExternalClients
from services import setup_lifecycle

# The browser's submission-intent protocol (session ``capabilities``).
SUBMISSION_INTENT_VERSION = 1
# The browser's live-telemetry read (session ``capabilities``).
TELEMETRY_VERSION = 1
# A job's sign-in question, read and answered from the browser (WS2.1, session ``capabilities``).
INPUT_VERSION = 1
# The browser's own downloads' queue order, read and rearranged (WS2.2, session ``capabilities``).
QUEUE_ORDER_VERSION = 1
# The browser session's ``account.correspondence`` (1.0.17, session ``capabilities``).
ACCOUNT_CORRESPONDENCE_VERSION = 1

router = APIRouter()


def _through_local_port(request: Request) -> None:
    """The browser protocol, on the desktop application, only through its Local
    Port (``desktop_listener.browser_request``, 1.0.9): anywhere else it is not
    there at all."""
    from application.desktop_listener import browser_request
    if not browser_request(request):
        raise HTTPException(404)          # as an address with no route: nothing here says what it is

BROWSER_PROTOCOL = "downloadpulse.browser/1"

# Starting a pairing allocates in-memory state for ten minutes: ten starts
# per peer and sixty-four installation-wide per ten minutes keep the store
# (``MAX_PENDING`` = 64) within capacity even before expiry runs.
pairing_start_limiter = DualWindowRateLimiter(per_peer_limit=10, global_limit=64, window_seconds=600)
# A signed-in person viewing, approving or denying pairings: generous for a
# person, a ceiling for anything scripted against a session.
pairing_answer_limiter = DualWindowRateLimiter(per_peer_limit=30, global_limit=600, window_seconds=600)


# A connected browser asks for this server's identity proof before it sends its token: about
# twice a minute while it is in use, and before each send that carries a sign-in. Its answers
# are counted per browser token, never per peer: behind a reverse proxy, or on the network
# through the desktop's Local Port, every browser and any stranger share one peer, and a
# stranger's flood must never refuse a real browser its proof. A stranger who knows no token
# ID (a random UUID) reaches only the second budget: malformed requests and unknown token IDs,
# per peer and installation-wide. A real extension sends neither.
identity_token_limiter = DualWindowRateLimiter(per_peer_limit=600, global_limit=600 * 4096, window_seconds=600,
                                               max_peers=4096)
identity_refusal_limiter = DualWindowRateLimiter(per_peer_limit=60, global_limit=6000, window_seconds=600)
IDENTITY_VERSION = 1
_IDENTITY_NONCE = re.compile(r"[A-Za-z0-9_-]{22,128}")
_IDENTITY_ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]{1,2040}")


def _pairing_refused(exc: PairingRefused, status: int = 404) -> DisplayError:
    return DisplayError(status, str(exc), code=exc.code)


def _answer_allowed(request: Request) -> None:
    if not pairing_answer_limiter.allow(request.state.principal.account_id or peer_key(request)):
        raise DisplayError(429, "Too many connection requests; wait a few minutes.",
                           code="browser.pairing.rate_limited", headers={"Retry-After": "60"})


# ── browser trust (``auth.browser_trust``, AUDIT-1.0.16 AC-01) ───────────────

# A connection's upgrade starts, per browser token: a person secures a connection once.
trust_start_limiter = DualWindowRateLimiter(per_peer_limit=5, global_limit=600, window_seconds=600)


def trust_origin() -> str | None:
    """The one origin every sealed and authenticated message names (review S1):
    ``http://127.0.0.1:<Local Port>`` -- however the extension spells the
    address (``localhost`` too), it names this. None: no Local Port (a server
    installation, or Local Port down), where no connection can be secured or
    used as secured; a secured row is then refused, never taken as plaintext
    (``_secured``, release review V-6)."""
    from core.config import desktop_installation
    if not desktop_installation():
        return None
    from application.desktop_listener import listener
    port = listener.listening_port()
    return f"http://127.0.0.1:{port}" if port else None


def _trust_refused(exc: trust.TrustRefused, status: int = 400) -> DisplayError:
    return DisplayError(status, str(exc), code=exc.code)


def _request_nonce(request: Request) -> str:
    nonce = request.headers.get("x-dp-nonce", "")
    if not trust.IDENTIFIER.fullmatch(nonce):
        raise _trust_refused(trust.TrustRefused("A secured connection's request needs its nonce.",
                                                code="browser.trust.nonce_required"))
    return nonce


def _method_path(request: Request) -> str:
    """The method and the path exactly as sent -- percent-encoded, as the
    extension writes it (``encodeURIComponent``), never decoded, no query
    (AUDIT-1.0.16 AC-01 review N6)."""
    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1").split("?", 1)[0] if raw else request.url.path
    return f"{request.method} {path}"


class Secured:
    """A request from a secured connection: its trust, and what it must be
    answered under (``answer``)."""

    def __init__(self, request: Request, token_id: str, epoch: str, root: bytes, origin: str):
        self.request, self.token_id, self.epoch, self.root, self.origin = request, token_id, epoch, root, origin
        self.nonce = _request_nonce(request)
        self.sealed_nonce = ""

    def open(self, body: object, op: str, resource: str = "") -> dict:
        """The one sealed envelope a secured connection sends (``{"sealed": ...}``
        and nothing beside it), opened: its single-use nonce consumed first,
        then authenticated against this operation, route, resource, connection
        and epoch. Every failure is the same refusal."""
        if not isinstance(body, dict) or set(body) != {"sealed"} or not isinstance(body["sealed"], dict):
            raise _trust_refused(trust.TrustRefused(
                "This connection is secured: DownloadPulse accepts this only sealed.",
                code="browser.trust.sealed_required"), 409)
        envelope = body["sealed"]
        if envelope.get("v") != 1 or envelope.get("epoch") != self.epoch \
                or not trust.nonces.consume(envelope.get("nonce"), self.token_id, self.epoch):
            raise _trust_refused(trust.TrustRefused())
        aad = trust.seal_aad(op, self.origin, self.token_id, self.epoch, envelope["nonce"],
                             _method_path(self.request), resource)
        try:
            opened = _json.loads(trust.open_sealed(self.root, envelope, aad))
        except trust.TrustRefused as exc:
            raise _trust_refused(exc) from None
        except ValueError:
            raise _trust_refused(trust.TrustRefused()) from None
        if not isinstance(opened, dict):
            raise _trust_refused(trust.TrustRefused())
        self.sealed_nonce = envelope["nonce"]
        return opened

    def answer(self, kind: str, content, status: int = 200) -> JSONResponse:
        """``content`` authenticated for this request: bound to its own nonce and, when it was
        sealed, to the issued nonce its seal named (``<own>.<issued>``), so an answer to one
        sealed request never verifies for another, whatever travelled beside it (AC-01 LI-A)."""
        payload = _json.dumps(content, separators=(",", ":"), sort_keys=True)
        bound = f"{self.nonce}.{self.sealed_nonce}" if self.sealed_nonce else self.nonce
        mac = trust.answer_mac(self.root, kind, self.origin, self.token_id, self.epoch, bound,
                               _method_path(self.request), payload)
        return JSONResponse(status_code=status, content={"payload": payload,
                                                         "auth": {"v": 1, "epoch": self.epoch, "mac": mac}})


async def _secured(request: Request) -> Secured | None:
    """This browser token's secured connection, or None (an unsecured one). One
    whose trust key cannot be recovered here (B2: a restored backup, or no
    readable wrapping key) is refused outright -- never taken as unsecured --
    until its person secures it again."""
    principal = request.state.principal
    origin = trust_origin()
    try:
        found = await accounts.browser_trust(principal.credential_id)
    except trust.TrustBusy:
        raise _trust_busy() from None
    except trust.TrustUnavailable:
        raise _trust_lost() from None
    if found is None:
        return None
    if origin is None:
        # A secured connection where no Local Port names the origin its seals need (release
        # review V-6): its Local Port stopped while this request was under way, or a desktop's
        # backup was restored into a server installation. Refused like any it cannot hold --
        # never taken as unsecured, so never a plaintext request (B2).
        from core.config import desktop_installation
        raise (_trust_busy() if desktop_installation() else _trust_lost())
    epoch, root = found
    return Secured(request, principal.credential_id, epoch, root, origin)


def _not_secured() -> DisplayError:
    return DisplayError(409, "This connection is not secured.", code="browser.trust.not_secured")


def _trust_lost() -> DisplayError:
    """A secured connection whose trust DownloadPulse cannot use here (B2): refused until secured again."""
    return DisplayError(409, "DownloadPulse no longer holds this browser's secure connection. Secure it again in the extension.",
                        code="browser.trust.lost")


def _trust_busy() -> DisplayError:
    """The wrapping key could not be read just now (F-3): neither secured nor lost; try again."""
    return DisplayError(503, "DownloadPulse can't check this browser's secure connection right now. Try again shortly.",
                        code="browser.trust.busy", headers={"Retry-After": "5"})


def _enroll(body: object) -> dict:
    try:
        return trust.start_content(body)
    except trust.TrustRefused as exc:
        raise _trust_refused(exc, 422) from None


@router.post("/browser/v1/pairings/key", dependencies=[Depends(_through_local_port)])
async def browser_pairing_key(device_code: Annotated[str, Body(embed=True, max_length=256)] = "",
                              key: Annotated[str, Body(embed=True, max_length=64)] = ""):
    """A secure pairing's key exchange: the extension's key, after DownloadPulse
    committed to its own; DownloadPulse's key back. Its window now shows the
    numbers its person compares."""
    try:
        _pairing, accept_key = await pairing_store.exchange_keys(device_code, key)
    except PairingRefused as exc:
        raise _pairing_refused(exc) from None
    _bring_window_forward()
    return {"key": accept_key}


@router.post("/browser/v1/pairings/confirm", dependencies=[Depends(_through_local_port)])
async def browser_pairing_confirm(device_code: Annotated[str, Body(embed=True, max_length=256)] = "",
                                  mac: Annotated[dict | None, Body(embed=True)] = None):
    """``pending`` | ``slow_down`` | ``denied`` | ``failed`` | ``expired`` |
    ``approved`` (DownloadPulse's MAC, the new connection and its token sealed
    to this exchange; repeatable with the same MAC until it expires)."""
    return await pairing_store.confirm(device_code, mac)


@router.post("/browser/v1/pairings/cancel", dependencies=[Depends(_through_local_port)])
async def browser_pairing_cancel(device_code: Annotated[str, Body(embed=True, max_length=256)] = ""):
    await pairing_store.cancel(device_code)
    return {"ok": True}


@router.post("/browser/v1/trust/start", dependencies=[Depends(_through_local_port)])
async def browser_trust_start(request: Request, enroll: Annotated[dict | None, Body(embed=True)] = None):
    """Secure this connection in place (its one-time upgrade): DownloadPulse's
    commitment. Only DownloadPulse on this computer secures connections."""
    origin = trust_origin()
    if origin is None:
        raise DisplayError(409, "Only DownloadPulse on this computer secures a browser's connection.",
                           code="browser.trust.unavailable")
    principal = request.state.principal
    content = _enroll(enroll)
    if not trust_start_limiter.allow(principal.credential_id):
        raise DisplayError(429, "Too many requests; wait a few minutes.", code="browser.trust.rate_limited",
                           headers={"Retry-After": "60"})
    rows = await accounts.list_tokens(principal.account_id)
    label = next((str(row["label"]) for row in rows if str(row["id"]) == principal.credential_id), "")
    pairing = await pairing_store.start_upgrade(principal.credential_id, principal.account_id, label, content,
                                                origin, peer_key(request))
    exchange = pairing.exchange
    return {"protocol": BROWSER_PROTOCOL, "trust": trust.TRUST_VERSION, "transaction_id": exchange.transaction,
            "from_device": exchange.accept_device, "commitment": exchange.commitment,
            "expires_in": PAIRING_SECONDS}


@router.post("/browser/v1/trust/key", dependencies=[Depends(_through_local_port)])
async def browser_trust_key(request: Request, key: Annotated[str, Body(embed=True, max_length=64)] = ""):
    try:
        _pairing, accept_key = await pairing_store.exchange_keys(None, key,
                                                                 token_id=request.state.principal.credential_id)
    except PairingRefused as exc:
        raise _pairing_refused(exc) from None
    _bring_window_forward()
    return {"key": accept_key}


@router.post("/browser/v1/trust/confirm", dependencies=[Depends(_through_local_port)])
async def browser_trust_confirm(request: Request, mac: Annotated[dict | None, Body(embed=True)] = None):
    return await pairing_store.confirm(None, mac, token_id=request.state.principal.credential_id)


@router.post("/browser/v1/trust/cancel", dependencies=[Depends(_through_local_port)])
async def browser_trust_cancel(request: Request):
    await pairing_store.cancel(None, token_id=request.state.principal.credential_id)
    return {"ok": True}


@router.post("/browser/v1/trust/nonce", dependencies=[Depends(_through_local_port)])
async def browser_trust_nonce(request: Request):
    """One single-use nonce for one sealed request (AC-01 P3): held in memory
    only, so a restart refuses every envelope sealed before it."""
    secured = await _secured(request)
    if secured is None:
        raise _not_secured()
    return {"nonce": trust.nonces.issue(secured.token_id, secured.epoch), "expires_in": trust.NONCE_SECONDS}


def _bring_window_forward() -> None:
    from core.config import desktop_installation
    if desktop_installation():
        from application.desktop_control import request_show
        request_show()


@router.post("/browser/v1/pairings", dependencies=[Depends(_through_local_port)])
async def start_browser_pairing(request: Request,
                                client_name: Annotated[str, Body(embed=True, max_length=256)] = "",
                                enroll: Annotated[dict | None, Body(embed=True)] = None):
    """Start a pairing. The extension shows ``user_code`` and opens
    ``verification_path`` on this server; it polls with ``device_code``.

    With ``enroll`` (a Matrix ``m.sas.v1`` start), DownloadPulse on this
    computer answers with its commitment instead: a secure pairing, compared
    and approved in DownloadPulse's own window (AC-01). A server installation
    ignores it: the extension pairs as before."""
    if not pairing_start_limiter.allow(peer_key(request)):
        raise DisplayError(429, "Too many connection requests; wait a few minutes.",
                           code="browser.pairing.rate_limited", headers={"Retry-After": "60"})
    # Until Finish, no account a person could approve the pairing with is
    # settled yet: refused before any pairing state is allocated. Not 401-405,
    # which the extension reads as a server too old to pair.
    if not (await setup_lifecycle.initial_setup()).complete:
        raise DisplayError(409, "Finish setting up DownloadPulse first, then connect again.",
                           code="browser.pairing.setup_incomplete")
    origin = trust_origin() if enroll is not None else None
    content = _enroll(enroll) if origin is not None else None
    try:
        pairing, device_code = await pairing_store.start(client_name, peer_key(request), enroll=content,
                                                         origin=origin or "")
    except PairingRefused as exc:
        raise _pairing_refused(exc, 503 if exc.code == "browser.pairing.busy" else 422) from None
    if pairing.exchange is not None:
        exchange = pairing.exchange
        return {"protocol": BROWSER_PROTOCOL, "device_code": device_code,
                "enroll": {"trust": trust.TRUST_VERSION, "transaction_id": exchange.transaction,
                           "from_device": exchange.accept_device, "commitment": exchange.commitment},
                "expires_in": PAIRING_SECONDS, "interval": POLL_INTERVAL_SECONDS}
    # An older extension's pairing: on the desktop application, approved in its window too.
    _bring_window_forward()
    return {"protocol": BROWSER_PROTOCOL, "device_code": device_code, "user_code": pairing.user_code,
            "verification_path": f"/?connect-browser={pairing.user_code}",
            "expires_in": PAIRING_SECONDS, "interval": POLL_INTERVAL_SECONDS}


@router.post("/browser/v1/pairings/poll", dependencies=[Depends(_through_local_port)])
async def poll_browser_pairing(device_code: Annotated[str, Body(embed=True, max_length=256)] = ""):
    """``pending`` | ``slow_down`` | ``denied`` | ``expired`` | ``approved``
    (with the raw token, exactly once)."""
    return await pairing_store.poll(device_code)


def _identity_rate_limited() -> DisplayError:
    return DisplayError(429, "Too many requests; wait a few minutes.",
                        code="browser.identity.rate_limited", headers={"Retry-After": "60"})


@router.post("/browser/v1/identity", dependencies=[Depends(_through_local_port)])
async def prove_browser_identity(request: Request,
                                 token_id: Annotated[str, Body(embed=True, max_length=64)] = "",
                                 nonce: Annotated[str, Body(embed=True, max_length=128)] = "",
                                 origin: Annotated[str, Body(embed=True, max_length=2048)] = ""):
    """Prove this server is the one that issued browser token ``token_id``
    (1.0.8, ``capabilities.identity``), so the extension never hands its token,
    or a person's sign-in, to something else listening at the address it knows
    (another program on 127.0.0.1:8095). No credential is sent -- that is the
    point -- and none is needed: the answer is
    ``HMAC-SHA256(SHA-256(token), context \\n nonce \\n origin)``
    (``accounts.browser_identity_proof``), which only a holder of the token or
    of this server's record of it can compute."""
    from application.desktop_listener import local_port_origin
    malformed = not _IDENTITY_NONCE.fullmatch(nonce) or not _IDENTITY_ORIGIN.fullmatch(origin)
    # A secured connection (AC-01): answered by its trust key alone (identity v2), under the
    # one canonical origin; the v1 proof, which any holder of the token can compute, never.
    canonical = trust_origin()
    try:
        secured = (await accounts.browser_trust(token_id)
                   if canonical and not malformed and local_port_origin(origin) else None)
    except trust.TrustBusy:
        raise _trust_busy() from None     # never the older proof for a moment's failure (F-3)
    except trust.TrustUnavailable:
        secured = None        # its key lost here (B2): the older proof says so (accounts.browser_identity_proof)
    if secured is not None:
        if not identity_token_limiter.allow(token_id):
            raise _identity_rate_limited()
        epoch, root = secured
        return {"protocol": BROWSER_PROTOCOL, "identity": 2, "epoch": epoch,
                "proof": trust.identity_proof(root, canonical, token_id, epoch, nonce)}
    # The desktop application vouches only for the address it listens on now (1.0.9, AUDIT-1.0.9 R1-1).
    try:
        proof = (None if malformed or not local_port_origin(origin)
                 else await accounts.browser_identity_proof(token_id, nonce, origin))
    except trust.TrustBusy:
        raise _trust_busy() from None
    if proof is None:
        # Malformed, or no such browser token: counted per peer and installation-wide.
        if not identity_refusal_limiter.allow(peer_key(request)):
            raise _identity_rate_limited()
        if malformed:
            raise DisplayError(422, "An identity check needs a nonce and the server's address.",
                               code="browser.identity.invalid")
        raise DisplayError(404, "Connected browser not found.", code="browser.identity.unknown")
    # A known browser token's answers: counted for that token alone, whoever else asks.
    if not identity_token_limiter.allow(token_id):
        raise _identity_rate_limited()
    return {"protocol": BROWSER_PROTOCOL, "identity": IDENTITY_VERSION, "proof": proof}


def _not_on_desktop() -> None:
    """On the desktop application a browser is approved only in its own window
    (AC-01 P2): a browser tab -- which anything listening on this computer can
    serve, or open -- never approves one."""
    from core.config import desktop_installation
    if desktop_installation():
        raise DisplayError(409, "Approve this browser in the DownloadPulse window.",
                           code="browser.pairing.approve_in_window")


@router.get("/account/browser-pairings/{user_code}")
async def pending_browser_pairing(request: Request, user_code: str):
    """What the signed-in person is asked to approve: never the device code."""
    _not_on_desktop()
    _answer_allowed(request)
    try:
        pairing = await pairing_store.pending(user_code)
    except PairingRefused as exc:
        raise _pairing_refused(exc) from None
    return {"user_code": pairing.user_code, "client_name": pairing.client_name,
            "requested_at": pairing.created_at, "expires_in": PAIRING_SECONDS}


@router.post("/account/browser-pairings/{user_code}/approve")
async def approve_browser_pairing(request: Request, user_code: str,
                                  label: Annotated[str, Body(embed=True, max_length=128)] = ""):
    """Connect the browser to the signed-in person's own account."""
    _not_on_desktop()
    _answer_allowed(request)
    principal = request.state.principal
    try:
        pairing = await pairing_store.approve(user_code, principal.account_id, label)
    except PairingRefused as exc:
        raise _pairing_refused(exc) from None
    except AccountRefused as exc:
        raise refusal(403 if exc.code == "account.browser_not_permitted" else 422, str(exc), exc) from None
    return {"ok": True, "browser": {"id": pairing.token_id, "label": pairing.token_label}}


@router.post("/account/browser-pairings/{user_code}/deny")
async def deny_browser_pairing(request: Request, user_code: str):
    _not_on_desktop()
    _answer_allowed(request)
    try:
        await pairing_store.deny(user_code)
    except PairingRefused as exc:
        raise _pairing_refused(exc) from None
    return {"ok": True}


def _public_browser(row: dict) -> dict:
    return {"id": str(row["id"]), "label": str(row["label"]), "created_at": row["created_at"],
            "last_seen_at": row.get("last_seen_at")}


@router.get("/account/browsers")
async def list_own_browsers(request: Request):
    """The signed-in person's own connected browsers."""
    rows = await accounts.list_tokens(request.state.principal.account_id)
    return {"browsers": [_public_browser(row) for row in rows if row.get("kind") == TOKEN_KIND_BROWSER]}


@router.delete("/account/browsers/{token_id}")
async def disconnect_own_browser(request: Request, token_id: str):
    """Disconnect one of the signed-in person's own browsers; another
    account's token, or an Integration token, is simply not found."""
    account_id = request.state.principal.account_id
    if not await accounts.revoke_token(account_id, token_id, kind=TOKEN_KIND_BROWSER, actor_id=account_id):
        raise DisplayError(404, "Connected browser not found.", code="account.browser_token_not_found")
    return {"ok": True}


@router.get("/browser-tokens")
async def list_all_browser_tokens():
    """An Admin's view of every connected browser (Users & Access ›
    Integration Accounts): revoked through the account token route like any
    token. A listing, not an account: each browser stays its person's."""
    return {"browsers": [{"id": str(row["id"]), "label": str(row["label"]), "account_id": str(row["account_id"]),
                          "account_name": str(row["account_name"]), "created_at": row["created_at"],
                          "last_seen_at": row.get("last_seen_at")} for row in await accounts.list_browser_tokens()]}


def _cookies_travel_sealed_only() -> bool:
    """D-T4 (core 1.0.20): DownloadPulse on this computer can secure every
    connection to it, so a website's sign-in (``cookies``) is taken there only
    over a secured one. A server installation cannot secure one, and is reached
    over HTTPS that it does not see itself."""
    from core.config import desktop_installation
    return desktop_installation()


def _request_context_capabilities() -> dict:
    """What a link submission may bring with it (``transfers.request_context``):
    its sign-in on the links' own site and the page it came from. Core hands
    them to whichever integration fetches the links, so they are offered for
    every link, not only for a video."""
    from transfers import request_context as held
    return {"cookies": {"max_count": held.MAX_COOKIES, "max_bytes": held.MAX_BYTES, "sources": ["links"]},
            "referrer": {"max_length": held.MAX_REFERRER, "sources": ["links"]}}


@router.get("/browser/v1/session", dependencies=[Depends(_through_local_port)])
async def browser_session(request: Request, application: ApplicationService = Depends(get_application)):
    """Which connection this browser token is, and the protocol this server
    speaks: how the extension verifies a pairing and a server's version; and
    its person's appearance, which the extension's own pages follow."""
    from services import account_appearance
    principal = request.state.principal
    rows = await accounts.list_tokens(principal.account_id)
    label = next((str(row["label"]) for row in rows if str(row["id"]) == principal.credential_id), "")
    capabilities = {"sources": sorted(BROWSER_SOURCE_KINDS), "controls": ["pause", "resume"],
                    "withdraw": True, "estimate": True,
                    # This server answers ``POST /browser/v1/identity`` (1.0.8): once seen, the
                    # extension asks for that proof before it sends this token again.
                    "identity": IDENTITY_VERSION,
                    # ``POST /browser/v1/links/intent`` and a links job's ``acquisition_scopes``: the
                    # extension asks its person everything before it submits, and sends Individual
                    # transfers as one job per member. Without it, the extension never offers them.
                    "submission_intent": SUBMISSION_INTENT_VERSION,
                    # ``GET /browser/v1/telemetry`` (1.0.15): the live figures of this browser's
                    # downloading jobs, which its open popup reads every 500 ms. Without it, the
                    # popup shows what its job listing says.
                    "telemetry": TELEMETRY_VERSION,
                    # ``GET``/``POST /browser/v1/jobs/{id}/input`` (WS2.1): the sign-in DownloadPulse asks
                    # a job for, shown and answered from the browser where it may be. Without it, the
                    # extension says to answer in DownloadPulse.
                    "input": INPUT_VERSION,
                    # ``GET``/``POST /browser/v1/queue`` (WS2.2): the order of this browser's own
                    # downloads in DownloadPulse's queue, and its person's rearrangement of them within
                    # their own places. Without it, the extension offers no grab handle.
                    "queue_order": QUEUE_ORDER_VERSION,
                    # A links job's ``resource_addresses`` (1.0.17): where a browser download was
                    # asked for, when what is sent is where it was led to -- so it is named as the
                    # resource it is. Without it, the extension sends the link alone.
                    "resource_naming": RESOURCE_NAMING_VERSION,
                    # ``account.correspondence`` below (1.0.17, AUDIT-1.0.17 R2-1): which account of this
                    # DownloadPulse the token is, stable across renames and re-pairing, so the browser keeps
                    # its local history with that account. Without it, the extension restores no history.
                    "account_correspondence": ACCOUNT_CORRESPONDENCE_VERSION}
    capabilities.update(_request_context_capabilities())
    # ``POST /browser/v1/trust/*`` (AC-01): DownloadPulse on this computer secures this connection;
    # ``secured``: whether it is. Never a reason to send anything in the clear.
    if trust_origin() is not None:
        capabilities["trust"] = trust.TRUST_VERSION
        try:
            capabilities["secured"] = await accounts.browser_trust(principal.credential_id) is not None
        except trust.TrustUnavailable:
            capabilities["secured"] = False
        except trust.TrustBusy:
            capabilities["secured"] = True     # still secured: only this moment's read failed (F-3)
    if _cookies_travel_sealed_only() and not capabilities.get("secured"):
        # Not offered where it would be refused: an older extension then sends the link without it, and says so.
        del capabilities["cookies"]
    return {"protocol": BROWSER_PROTOCOL, "token": {"id": principal.credential_id, "label": label},
            # ``correspondence``: this token's own account's opaque value (``auth.accounts
            # .account_correspondence``). Only ever this account's; the only browser route naming
            # it. Not a credential: no route takes it as proof of authority.
            "account": {"display_name": principal.display_name,
                        "correspondence": await accounts.account_correspondence(principal.account_id)},
            "capabilities": capabilities,
            # The person's own appearance (services.account_appearance, its one owner): the
            # mode and the palette chosen for each mode, as palette IDs. The extension draws
            # its own pages in it (operator, 2026-11-18).
            "appearance": await account_appearance.load(principal.account_id)}


@router.delete("/browser/v1/session", dependencies=[Depends(_through_local_port)])
async def disconnect_this_browser(request: Request):
    """Disconnect the browser this token belongs to, from the browser itself
    (the extension's Disconnect): the token that carries this request is
    revoked at once, journaled as disconnected by its owner. The work it
    sent is untouched."""
    principal = request.state.principal
    if not await accounts.revoke_token(principal.account_id, principal.credential_id, kind=TOKEN_KIND_BROWSER,
                                       actor_id=principal.account_id):
        raise DisplayError(404, "Connected browser not found.", code="account.browser_token_not_found")
    return {"ok": True}


@router.post("/browser/v1/application/show", dependencies=[Depends(_through_local_port)])
async def show_application():
    """The extension's Open DownloadPulse, for DownloadPulse on this computer:
    the installed desktop application brings its own window forward (its
    supervisor does, as the tray's Open does, on its next look) and answers
    ``{"desktop": true}``. A server has no window: ``{"desktop": false}``,
    and the extension opens the page instead. Nothing else is touched."""
    from core.config import desktop_installation
    if not desktop_installation():
        return {"desktop": False}
    from application.desktop_control import request_show
    request_show()
    return {"desktop": True}


# ── the browser's own downloads (``external.service``, browser jobs) ────────
#
# Each route is the external-client owner's operation, called with the
# browser token's principal: the same idempotency, listing, isolation,
# withdrawal and advisory controls an Integration has, with no delivery.


@router.post("/browser/v1/jobs", dependencies=[Depends(_through_local_port)])
async def submit_browser_job(request: Request, body: Annotated[dict, Body()],
                             application: ApplicationService = Depends(get_application)):
    """Submit one download (``idempotency_key`` required): a retry with the
    same key answers the same job (200), never a second download.

    From a secured connection (AC-01 P4) the WHOLE submission arrives sealed
    -- its links, files, page, cookies, name and key alike -- and is opened
    here and handed unchanged to the same owner; its receipt is authenticated."""
    secured = await _secured(request)
    if secured is not None:
        body = secured.open(body, "jobs.submit")
    elif body.get("cookies") and _cookies_travel_sealed_only():
        # Before anything is admitted: the same key answers the job sent again without them.
        raise _not_secured()
    job, created = await _call(ExternalClients(application).submit(request.state.principal, body))
    if secured is not None:
        return secured.answer("jobs.submit-receipt", job, 201 if created else 200)
    return JSONResponse(status_code=201 if created else 200, content=job)


@router.post("/browser/v1/links/intent", dependencies=[Depends(_through_local_port)])
async def browser_links_intent(request: Request, body: Annotated[dict, Body()],
                               application: ApplicationService = Depends(get_application)):
    """What a links job of ``links`` would ask its person (``ExternalClients
    .links_intent``): pure, nothing is admitted or remembered. From a secured
    connection its links arrive sealed (review B3: they are the same links a
    submission seals) and its answer is authenticated to that very request
    (AC-01 LI-A); elsewhere it is answered as before."""
    secured = await _secured(request)
    if secured is not None:
        body = secured.open(body, "links.intent")
    intent = await _call(ExternalClients(application).links_intent(request.state.principal, body))
    return secured.answer("links.intent-answer", intent) if secured is not None else intent


@router.get("/browser/v1/jobs", dependencies=[Depends(_through_local_port)])
async def list_browser_jobs(request: Request, application: ApplicationService = Depends(get_application),
                            after: Annotated[int, Query(ge=0)] = 0,
                            limit: Annotated[int, Query(ge=1, le=200)] = 100,
                            phase: Annotated[str | None, Query(max_length=32)] = None):
    """This browser's own downloads, by change cursor."""
    return await _call(ExternalClients(application).jobs(request.state.principal, after=after, limit=limit,
                                                         phase=phase))


@router.get("/browser/v1/telemetry", dependencies=[Depends(_through_local_port)])
async def browser_telemetry(request: Request, application: ApplicationService = Depends(get_application)):
    """The live progress, estimate and rate of this browser's downloads that
    are downloading now (``ExternalClients.telemetry``): read-only, its own
    jobs only, nothing refreshed or written."""
    return await _call(ExternalClients(application).telemetry(request.state.principal))


@router.get("/browser/v1/jobs/{job_id}", dependencies=[Depends(_through_local_port)])
async def get_browser_job(job_id: str, request: Request,
                          application: ApplicationService = Depends(get_application)):
    return await _call(ExternalClients(application).job(request.state.principal, job_id))


@router.post("/browser/v1/jobs/{job_id}/withdraw", dependencies=[Depends(_through_local_port)])
async def withdraw_browser_job(job_id: str, request: Request,
                               application: ApplicationService = Depends(get_application)):
    """Remove: withdraw this browser's request. The download stops only if
    nobody else still needs it; a finished download is kept."""
    return await _call(ExternalClients(application).withdraw(request.state.principal, job_id))


@router.get("/browser/v1/jobs/{job_id}/selection", dependencies=[Depends(_through_local_port)])
async def get_browser_job_selection(job_id: str, request: Request,
                                    application: ApplicationService = Depends(get_application)):
    """The playlist choice DownloadPulse holds this browser's job at (its Select
    entries), or ``{"awaiting": false}``: this browser's own jobs only."""
    return await _call(ExternalClients(application).selection(request.state.principal, job_id))


@router.post("/browser/v1/jobs/{job_id}/selection", dependencies=[Depends(_through_local_port)])
async def choose_browser_job_selection(job_id: str, request: Request, body: Annotated[dict, Body()],
                                       application: ApplicationService = Depends(get_application)):
    """Answer that choice (``{manifest_id, entry_ids}``) exactly as Select entries'
    Confirm does, while this browser's request is the transfer's only one."""
    return await _call(ExternalClients(application).choose(request.state.principal, job_id, body))


@router.post("/browser/v1/jobs/{job_id}/controls", dependencies=[Depends(_through_local_port)])
async def request_browser_control(job_id: str, request: Request, body: Annotated[dict, Body()],
                                  application: ApplicationService = Depends(get_application)):
    """Advisory pause/resume (``{kind, request_key}``): honoured only while
    this browser's request is the only one its download serves."""
    return await _call(ExternalClients(application).control(request.state.principal, job_id, body))


@router.get("/browser/v1/jobs/{job_id}/input", dependencies=[Depends(_through_local_port)])
async def get_browser_job_input(job_id: str, request: Request,
                                application: ApplicationService = Depends(get_application)):
    """The sign-in DownloadPulse holds this browser's job at, or ``{"awaiting": false}``:
    this browser's own jobs only; the question itself only where it may answer. To a
    secured connection, authenticated (AC-01 P4): the extension asks nothing it cannot
    verify DownloadPulse asked."""
    secured = await _secured(request)
    view = await _call(ExternalClients(application).input(request.state.principal, job_id))
    return secured.answer("input-challenge", view) if secured is not None else view


@router.post("/browser/v1/jobs/{job_id}/input", dependencies=[Depends(_through_local_port)])
async def answer_browser_job_input(job_id: str, request: Request,
                                   application: ApplicationService = Depends(get_application)):
    """Answer that question (``{challenge_id, generation, method, <its fields>}``) through
    the application's own input command, while this browser's request is the transfer's
    only one. Read here as raw bytes, as the application's input route reads them, so no
    parsing or validation error can carry a submitted value anywhere."""
    secured = await _secured(request)
    raw = await request.body()
    body: object = None
    try:
        limit = ExternalClients.MAX_INPUT_BYTES * (2 if secured is not None else 1)
        if len(raw) > limit:
            raise DisplayError(413, "Authentication input is too large", code="auth_input.too_large")
        try:
            body = _json.loads(raw)
        except (TypeError, ValueError):
            raise DisplayError(400, "Authentication input must be a JSON object", code="auth_input.not_object") from None
        if not isinstance(body, dict):
            raise DisplayError(400, "Authentication input must be a JSON object", code="auth_input.not_object")
        if secured is not None:
            # Sealed to the question as the extension was shown it: its ID and generation are
            # bound into the envelope, so it opens for no other question, job or connection.
            sealed = body.get("sealed") if isinstance(body.get("sealed"), dict) else {}
            resource = sealed.get("resource") if isinstance(sealed.get("resource"), str) else ""
            opened = secured.open({"sealed": {k: v for k, v in sealed.items() if k != "resource"}}
                                  if set(body) == {"sealed"} else body, "jobs.input", resource)
            body.clear()
            body = opened
            if f"{body.get('challenge_id')}|{body.get('generation')}" != resource:
                raise _trust_refused(trust.TrustRefused())
        verdict = await _call(ExternalClients(application).answer_input(request.state.principal, job_id, body))
        return secured.answer("input-verdict", verdict) if secured is not None else verdict
    finally:
        raw = b""
        if isinstance(body, dict):
            body.clear()


@router.get("/browser/v1/queue", dependencies=[Depends(_through_local_port)])
async def browser_queue_order(request: Request, application: ApplicationService = Depends(get_application)):
    """This browser's own downloads its person may place, in DownloadPulse's queue order."""
    return await _call(ExternalClients(application).queue_order(request.state.principal))


@router.post("/browser/v1/queue", dependencies=[Depends(_through_local_port)])
async def rearrange_browser_queue(request: Request, body: Annotated[dict, Body()],
                                  application: ApplicationService = Depends(get_application)):
    """Rearrange them within their own places (``{order, expected}``): every other
    download keeps its place; refused unchanged when the order moved since."""
    return await _call(ExternalClients(application).reorder(request.state.principal, body))
