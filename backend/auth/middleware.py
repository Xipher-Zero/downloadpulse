from __future__ import annotations

import base64
import binascii
import html
from collections.abc import Awaitable, Callable, Iterable
from urllib.parse import quote

from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from auth.accounts import DEFAULT_ADMIN_ID, TOKEN_KIND_INTEGRATION, admitted, resolve_token
from auth.manager import (
    PasswordAuthenticationBusy,
    password_proof_current,
    verify_local_credentials,
)
from auth.models import AuthMechanism, Principal
from auth.permissions import non_route_capability, permits
from auth.policy import (
    MUTATING_HTTP_METHODS,
    interactive_auth_enabled,
    is_public_path,
    normalized_origin,
    public_base_url_bootstrap_origin,
    oidc_auth_enabled,
    request_reaches_from_internet,
    password_auth_enabled,
    safe_return_path,
    standalone_deployment,
    trusted_request_origin,
)
from auth.sessions import CSRF_HEADER, session_cookie_token, session_store
from auth.transitions import (
    authentication_configuration_lock,
    holds_authentication_configuration_lock,
    settings_transition_rejection,
)
from core.branding import APP_SHORT_NAME
from api import arr_sabnzbd_protocol as sabnzbd_protocol
from core.config import get_settings
from external.arr import QUERY_KEY_PATHS, adapter_of, available


CallNext = Callable[[Request], Awaitable[Response]]


def _attach_principal(request: Request, principal: Principal) -> None:
    request.state.principal = principal


def _attach_session(request: Request, token: str) -> None:
    request.state.auth_session_token = token


def _has_basic_scheme(header: str) -> bool:
    scheme, separator, _token = str(header or "").strip().partition(" ")
    return bool(separator and scheme.casefold() == "basic")


def _has_bearer_scheme(header: str) -> bool:
    scheme, separator, _token = str(header or "").strip().partition(" ")
    return bool(separator and scheme.casefold() == "bearer")


def _decode_bearer_token(header: str) -> str | None:
    scheme, separator, token = str(header or "").strip().partition(" ")
    if not separator or scheme.casefold() != "bearer":
        return None
    token = token.strip()
    if not token or len(token) > 4096 or any(ch.isspace() for ch in token):
        return None
    return token


def _decode_basic_credentials(header: str) -> tuple[str, str] | None:
    scheme, separator, token = str(header or "").strip().partition(" ")
    if not separator or scheme.casefold() != "basic":
        return None
    token = token.strip()
    if not token:
        return None
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError, UnicodeError):
        return None
    username, credential_separator, password = decoded.partition(":")
    if not credential_separator:
        return None
    return username, password


def _unauthorized(*, basic_challenge: bool = False, bearer_challenge: bool = False) -> Response:
    headers = None
    if bearer_challenge:
        headers = {"WWW-Authenticate": "Bearer"}
    elif basic_challenge:
        headers = {"WWW-Authenticate": f'Basic realm="{APP_SHORT_NAME}"'}
    return JSONResponse(content={"detail": "Unauthorized", "code": "auth.unauthorized", "params": {}}, status_code=401,
                        headers=headers)


def _authentication_busy() -> Response:
    return JSONResponse(
        content={"detail": "Too many authentication attempts are already being processed"},
        status_code=429,
        headers={"Retry-After": "2"},
    )


def _is_browser_navigation(request: Request) -> bool:
    if request.method.upper() != "GET" or request.url.path.startswith("/api/"):
        return False
    accept = str(request.headers.get("Accept", "") or "").casefold()
    return "text/html" in accept


def _browser_login_redirect(request: Request) -> Response:
    target = request.url.path or "/"
    if request.url.query:
        target += "?" + request.url.query
    target = safe_return_path(target)
    return RedirectResponse(url=f"/login?next={quote(target, safe='')}", status_code=303)


def _oidc_ready(cfg) -> bool:
    if not oidc_auth_enabled(cfg):
        return False
    from auth.oidc import oidc_auth_ready

    return oidc_auth_ready(cfg)


def session_record_valid(record, cfg) -> bool:
    """Whether a stored application session still admits its request.

    The mechanism that issued it must still be enabled under the current
    configuration (and, for OIDC, the exact configuration that proved it).
    Its account is current by construction: every account change revokes the
    account's sessions (``auth.accounts``) in the same critical section. A
    Standalone installation admits the default Admin's sessions alone."""
    if record is None or not record.principal.account_id:
        return False
    if standalone_deployment(cfg) and record.principal.account_id != DEFAULT_ADMIN_ID:
        return False
    mechanism = record.principal.mechanism
    if mechanism is AuthMechanism.PASSWORD_SESSION:
        return password_auth_enabled(cfg)
    if mechanism is AuthMechanism.OIDC_SESSION:
        if not _oidc_ready(cfg):
            return False
        from auth.oidc_version import oidc_configuration_version

        current_version = oidc_configuration_version(cfg)
        return bool(current_version and record.credential_version == current_version)
    return False


async def _admit_authenticated(
    request: Request,
    call_next: CallNext,
    principal: Principal,
    cfg,
) -> Response:
    # A path outside ``/api/`` is the interface, unless it is the one routed
    # protocol endpoint there: SABnzbd's exact ``/api``, which its routed
    # action authorizes like every other.
    routed = request.url.path.startswith("/api/") or request.url.path in QUERY_KEY_PATHS
    if not routed and not permits(
        principal, non_route_capability(request.url.path),
    ):
        # The interface and the API documentation are not routed actions, so
        # the one policy is applied to them here; routed actions are
        # authorized by the application dependency (``authorize_request``).
        return JSONResponse(content={"detail": "Forbidden", "code": "auth.forbidden", "params": {}}, status_code=403)
    rejection = await settings_transition_rejection(request, principal, cfg)
    if rejection is not None:
        return rejection
    return await call_next(request)


async def _initial_setup_complete() -> bool:
    from services.setup_lifecycle import initial_setup

    return (await initial_setup()).complete


_SETUP_FROM_INTERNET = "setup.from_internet"


def _setup_from_internet_refused(request: Request) -> Response:
    """The refusal of an unfinished setup reached from the internet: the
    API's ``{detail, code, params}``, or for a browser page a self-contained
    page (every asset is behind this same gate) in the pre-sign-in language."""
    from core.localization import message, pre_sign_in_locale

    path = str(request.url.path or "")
    if path.startswith("/api/"):
        return JSONResponse(
            {"detail": "Finish setting up DownloadPulse from your own network first: setup is not available "
                       "from the internet.", "code": _SETUP_FROM_INTERNET, "params": {}},
            status_code=403, headers={"Cache-Control": "no-store"})
    locale = pre_sign_in_locale()
    title = html.escape(message(f"{_SETUP_FROM_INTERNET}.title", locale))
    body = html.escape(message(f"{_SETUP_FROM_INTERNET}.body", locale))
    page = (f'<!doctype html><html lang="{html.escape(locale, quote=True)}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>'
            '<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#050814;'
            'color:#e8ebf5;font:16px/1.5 system-ui,sans-serif}main{max-width:34rem;padding:24px}'
            'h1{font-size:1.4rem;margin:0 0 .6rem}p{margin:0;color:#b8bfd6}</style></head>'
            f'<body><main><h1>{title}</h1><p>{body}</p></main></body></html>')
    # Its own policy, stricter than the application's: the page runs no script and loads nothing.
    return Response(content=page, status_code=403, media_type="text/html",
                    headers={"Cache-Control": "no-store",
                             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                                        "base-uri 'none'; frame-ancestors 'none'"})


async def _admit_standalone(request: Request, call_next: CallNext, cfg) -> Response:
    """No interactive authentication: the request acts as the standalone
    installation's one Admin-equivalent principal, never as an anonymous
    tenant of a multi-user installation.

    That principal is granted for this installation's own authority only. A
    browser page rebound to a foreign name carries no credential, so without
    this check it would read everything the Admin can, Origin or not. The
    authority is the one the mutation boundary already decides, including its
    single reverse-proxy bootstrap allowance.

    Until the installation's first-run setup is finished, a request that may
    come from the internet (``request_reaches_from_internet``) is refused here,
    before that allowance: anyone could otherwise finish setting up a server
    whose port reached the internet before its owner did. The home network, a
    VPN and this computer are unaffected, and once setup is finished an
    installation its owner chose to leave open is open to whoever reaches it."""
    if request_reaches_from_internet(request) and not await _initial_setup_complete():
        return _setup_from_internet_refused(request)
    if (trusted_request_origin(request, settings=cfg) is None
            and public_base_url_bootstrap_origin(request, cfg) is None):
        return Response(content="Forbidden authority", status_code=403)
    principal = Principal.standalone()
    _attach_principal(request, principal)
    return await _admit_authenticated(request, call_next, principal, cfg)


async def enforce_general_web_security(
    request: Request,
    call_next: CallNext,
    *,
    allowed_origins: Iterable[str] = (),
) -> Response:
    """Reject untrusted browser mutations independently of authentication."""
    if request.method.upper() not in MUTATING_HTTP_METHODS:
        return await call_next(request)

    origin = str(request.headers.get("Origin", "") or "").strip()
    fetch_site = str(request.headers.get("Sec-Fetch-Site", "") or "").strip().casefold()
    if not origin:
        if fetch_site == "cross-site":
            return Response(content="Forbidden request context", status_code=403)
        return await call_next(request)
    if browser_extension_request(request.url.path, origin):
        return await call_next(request)

    # Host is client-controlled browser input. Establish an intentionally trusted
    # application authority before comparing Origin with it. The operator-owned
    # public base URL covers reverse-proxy deployments; direct localhost/IP and
    # the transport-owned ASGI server authority preserve ordinary local access.
    settings = get_settings()
    request_identity = trusted_request_origin(request, settings=settings)
    origin_identity = normalized_origin(origin)
    if request_identity is None:
        # A reverse-proxy deployment has no trusted authority until the operator
        # establishes one, and the only way to establish it is a mutation --
        # which this boundary refuses. That is a bootstrap deadlock, not a
        # policy. The ONE way out is admitting the single mutation that creates
        # the authority, and only while no authority exists; the route below is
        # what enforces that the mutation really is only that. Nothing else is
        # relaxed, and the allowance disappears the moment the value is stored.
        if public_base_url_bootstrap_origin(request, settings) is not None:
            return await call_next(request)
        return Response(content="Forbidden authority", status_code=403)

    configured_identities = {
        identity
        for item in allowed_origins
        if (identity := normalized_origin(str(item or "").strip())) is not None
    }
    configured_cross_origin = bool(
        origin_identity is not None and origin_identity in configured_identities
    )

    if fetch_site == "cross-site" and not configured_cross_origin:
        return Response(content="Forbidden request context", status_code=403)

    if (
        origin_identity is None
        or (origin_identity != request_identity and not configured_cross_origin)
    ):
        return Response(content="Forbidden origin", status_code=403)

    return await call_next(request)


# The browser-client API (``api.browser_routes``) is called from a browser
# extension's own background, whose requests carry the extension's origin
# (``chrome-extension://…``, ``moz-extension://…``), never this server's. Every
# route under this prefix is either credential-free (starting and polling a
# pairing, whose secret device code is the proof) or admits a browser token
# alone, sent explicitly as ``Authorization: Bearer`` -- a capability no
# session holds -- so no ambient credential (a cookie, HTTP Basic) can make
# any of them act. A web page cannot claim an extension origin, so pages stay
# refused here as everywhere else. Nothing outside this prefix is exempted.
BROWSER_CLIENT_PREFIX = "/api/browser/v1/"
_EXTENSION_ORIGIN_SCHEMES = ("chrome-extension://", "moz-extension://")


def browser_extension_request(path: str, origin: str) -> bool:
    origin = str(origin or "").strip().casefold()
    return (str(path or "").startswith(BROWSER_CLIENT_PREFIX)
            and any(origin.startswith(scheme) and len(origin) > len(scheme) for scheme in _EXTENSION_ORIGIN_SCHEMES))


def _protocol_key_refusal(message: str) -> Response:
    """The download-client protocol's own refusal: *arr reports a rejected key
    only from this body (HTTP 200), never from a status code."""
    return JSONResponse(content={"status": False, "error": message}, status_code=200)


async def _authenticate_query_key(request: Request, call_next: CallNext, cfg) -> Response:
    """A download-client protocol endpoint (``QUERY_KEY_PATHS``: SABnzbd's)
    whose client carries the Integration token as SABnzbd's ``apikey`` -- in
    the query string or in a POST form body, as SABnzbd itself reads it
    (``api.arr_sabnzbd_protocol``) -- or as a Bearer header. The key is
    verified exactly as a Bearer token is -- the same ``resolve_token``, the
    same Integration principal -- in every authentication mode. Nothing else
    authenticates here: no session cookie (so no browser can be made to act
    through it), no password, and never the open-mode standalone principal.

    Every key the request presents must be the same one: two different keys
    (header and query, query and body, or twice in one) are refused, never
    chosen between. A key in the header or query is verified before the body
    is read, so a wrong one is refused with its body unread. Only SABnzbd's
    keyless modes (``KEYLESS_MODES``) are answered to a request that presents
    no key at all."""
    try:
        return await _authenticate_sabnzbd_key(request, call_next, cfg)
    finally:
        await sabnzbd_protocol.close(request)


async def _protocol_principal(provided: str) -> Principal | None:
    if len(provided) > 4096 or any(ch.isspace() for ch in provided):
        return None
    resolved = await resolve_token(provided)
    # Only an Integration token speaks a download-client protocol; a person's
    # browser token is refused here exactly as an unknown key is.
    if resolved is None or resolved[3] != TOKEN_KIND_INTEGRATION:
        return None
    return Principal.integration_token(*resolved)


async def _authenticate_sabnzbd_key(request: Request, call_next: CallNext, cfg) -> Response:
    auth_header = str(request.headers.get("Authorization", "") or "")
    presented: set[str] = set()
    if _has_bearer_scheme(auth_header):
        header_key = _decode_bearer_token(auth_header)
        if header_key is None:
            return _protocol_key_refusal("API Key Required")
        presented.add(header_key)
    presented |= {value.strip() for value in request.query_params.getlist(sabnzbd_protocol.KEY) if value.strip()}
    if len(presented) > 1:
        return _protocol_key_refusal("API Key Incorrect")
    principal = None
    if presented:
        principal = await _protocol_principal(next(iter(presented)))
        if principal is None:
            return _protocol_key_refusal("API Key Incorrect")
    wire = await sabnzbd_protocol.read(request)
    presented |= wire.keys
    if len(presented) > 1:
        return _protocol_key_refusal("API Key Incorrect")
    if principal is None and presented:
        principal = await _protocol_principal(next(iter(presented)))
        if principal is None:
            return _protocol_key_refusal("API Key Incorrect")
    if principal is None:
        keyless = sabnzbd_protocol.keyless_answer(request)
        if keyless is not None:
            # Answered to anyone the dialect is exposed to, as by SABnzbd,
            # here at the boundary: the request stays anonymous and reaches
            # no routed action and nothing of any client.
            return keyless
        return _protocol_key_refusal("API Key Required")
    _attach_principal(request, principal)
    return await _admit_authenticated(request, call_next, principal, cfg)


async def _enforce_authentication_unlocked(request: Request, call_next: CallNext) -> Response:
    """Authentication implementation; caller serializes auth-config writes."""
    _attach_principal(request, Principal.anonymous())
    cfg = get_settings()

    # A download-client dialect no current delivery profile and token make
    # usable is not exposed: every path of it is the ordinary Not Found, for
    # every caller and method, before any credential is read or any refusal
    # names the protocol (``external.arr.available``).
    adapter = adapter_of(request.url.path)
    if adapter is not None and not await available(adapter):
        return JSONResponse(content={"detail": "Not Found"}, status_code=404)

    # CORS middleware is authoritative for preflight. OPTIONS carries no
    # application mutation and must reach it before interactive authentication.
    if request.method.upper() == "OPTIONS":
        return await call_next(request)

    if is_public_path(request.url.path):
        return await call_next(request)

    if request.url.path in QUERY_KEY_PATHS:
        return await _authenticate_query_key(request, call_next, cfg)

    session_token = session_cookie_token(request)
    if session_token:
        record = session_store.resolve(session_token)
        if record is not None and session_record_valid(record, cfg):
            _attach_principal(request, record.principal)
            _attach_session(request, session_token)
            if request.method.upper() in MUTATING_HTTP_METHODS:
                csrf = str(request.headers.get(CSRF_HEADER, "") or "")
                if not session_store.verify_csrf(session_token, csrf):
                    return JSONResponse(
                        content={"detail": "CSRF validation failed"},
                        status_code=403,
                    )
            return await _admit_authenticated(request, call_next, record.principal, cfg)
        session_store.revoke(session_token)

    auth_header = str(request.headers.get("Authorization", "") or "")

    if _has_bearer_scheme(auth_header):
        # Only an active Integration account's own token, or an active Admin
        # or User account's browser token, authenticates a bearer request, as
        # that account -- even in open mode, so its work stays attributed to
        # it. A browser token's authority is the browser client alone
        # (``auth.permissions.capabilities``), never its account's role. A bearer credential that
        # names no active token is refused in every mode: an explicit,
        # invalid credential never falls back to the standalone Admin.
        provided_token = _decode_bearer_token(auth_header)
        resolved = await resolve_token(provided_token) if provided_token is not None else None
        if resolved is not None:
            principal = Principal.integration_token(*resolved)
            _attach_principal(request, principal)
            return await _admit_authenticated(request, call_next, principal, cfg)
        return _unauthorized(bearer_challenge=True)

    if _has_basic_scheme(auth_header):
        if not password_auth_enabled(cfg):
            if not interactive_auth_enabled(cfg):
                return await _admit_standalone(request, call_next, cfg)
            return _unauthorized(basic_challenge=True)
        credentials = _decode_basic_credentials(auth_header)
        try:
            if credentials is None:
                await verify_local_credentials(request, "", "", settings=cfg)
                return _unauthorized(basic_challenge=True)
            provided_user, provided_pass = credentials
            proven = await verify_local_credentials(
                request,
                provided_user,
                provided_pass,
                allow_basic_success_cache=True,
                settings=cfg,
            )
        except PasswordAuthenticationBusy:
            return _authentication_busy()
        if proven is None:
            return _unauthorized(basic_challenge=True)
        if holds_authentication_configuration_lock(request):
            # The settings-mutation path already owns the non-reentrant
            # configuration lock in enforce_authentication().
            current = get_settings()
            account = await password_proof_current(proven, current)
        else:
            async with authentication_configuration_lock:
                current = get_settings()
                account = await password_proof_current(proven, current)
        # HTTP Basic authenticates exactly the account whose credential
        # matched -- never a role by username -- and only an active one.
        if not admitted(account, current):
            return _unauthorized(basic_challenge=True)
        principal = Principal.http_basic(account)
        _attach_principal(request, principal)
        return await _admit_authenticated(request, call_next, principal, current)

    if not interactive_auth_enabled(cfg):
        # Open mode still runs the auth-transition state machine. This is
        # critical when the standalone operator enables the first mechanism.
        return await _admit_standalone(request, call_next, cfg)

    if not (
        password_auth_enabled(cfg)
        or _oidc_ready(cfg)
    ):
        return JSONResponse(
            content={"detail": "Configured authentication is unavailable"},
            status_code=503,
        )

    if _is_browser_navigation(request):
        return _browser_login_redirect(request)

    return _unauthorized()


async def enforce_authentication(request: Request, call_next: CallNext) -> Response:
    """Outer authentication boundary for open, session, Bearer and Basic access."""
    if holds_authentication_configuration_lock(request):
        # Hold the lock from credential validation through FastAPI route
        # persistence. This closes the middleware-check/route-commit TOCTOU
        # window for both broad and dedicated settings APIs.
        async with authentication_configuration_lock:
            return await _enforce_authentication_unlocked(request, call_next)
    return await _enforce_authentication_unlocked(request, call_next)


# Compatibility name for phase-2 tests/downstream imports while the manager API
# settles. All requests now use the application-session-aware implementation.
enforce_password_http_auth = enforce_authentication
