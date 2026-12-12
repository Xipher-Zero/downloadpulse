"""Secret-safe user-facing source presentation helpers.

These helpers are deliberately separate from logging sanitization. Browser-facing
provenance may preserve useful identity from the durable user request, while log
sanitization remains free to redact long URLs wholesale.
"""
from __future__ import annotations

import re
from urllib.parse import unquote_plus, urlsplit, urlunsplit


def _middle_ellipsis(value: str, max_length: int | None) -> str:
    """Bound presentation text while retaining both source and filename identity.
    ``None`` asks for the complete value: shortening is display, not redaction."""
    if max_length is None:
        return value
    limit = max(24, int(max_length))
    if len(value) <= limit:
        return value
    marker = "…"
    tail = max(12, min(64, limit // 3))
    head = limit - tail - len(marker)
    return value[:head] + marker + value[-tail:]


_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def safe_public_host(value: object) -> str | None:
    """Return a bare, browser-safe DNS host name, or ``None``.

    The one host-only normalizer for browser-facing source identity: trimmed,
    lower-cased, a leading ``www.`` and any trailing dot removed, at most 253
    characters, and every label strictly ``[a-z0-9-]`` (no leading/trailing
    hyphen, at most 63 characters). Userinfo, ports, paths, queries,
    fragments, whitespace, and non-ASCII/malformed hosts all fail the label
    check, so they are rejected outright rather than repaired -- the caller
    must never fall back to the unsanitized input.
    """
    host = str(value or "").strip().lower().removeprefix("www.").rstrip(".")
    if not host or len(host) > 253:
        return None
    if any(not label or not _HOST_LABEL_RE.fullmatch(label) for label in host.split(".")):
        return None
    return host


_ROUTE_SCHEMES = frozenset({"http", "https", "ftp", "sftp", "scp", "ssh", "rsync", "rsync+ssh",
                            "webdav", "webdavs", "dav", "davs"})
_ROUTE_DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21, "sftp": 22, "scp": 22, "ssh": 22,
                        "rsync": 873, "rsync+ssh": 22, "webdav": 80, "dav": 80, "webdavs": 443, "davs": 443}


def safe_route_endpoint(value: object, *, max_length: int = 180) -> tuple[str | None, str | None]:
    """Return ``(route_origin, route_location)`` for a durable historical route
    endpoint, or ``(None, None)`` when it cannot be safely represented.

    Provider-neutral generalization of ``safe_original_http_resource``'s same
    parsing/redaction discipline across every URI-like transport DP presents
    through generic routing (DP 1.0.12 Route History identity correction):
    ``route_origin`` is bare ``scheme://hostname[:non-default-port]``;
    ``route_location`` additionally carries the safe path. An explicit port
    equal to the scheme's well-known default (Gate 9 revision 2) is dropped
    so ``https://host`` and ``https://host:443`` identify the SAME origin for
    both display and same-origin collision detection; a genuinely
    non-default port always remains visible. Userinfo, query, and fragment
    never survive in either. An unparseable or unsupported-scheme value
    fails closed to ``(None, None)`` rather than leaking the raw endpoint --
    the caller must never fall back to the unsanitized input.
    """
    raw = str(value or "").strip()
    if not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return None, None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.casefold()
        if scheme not in _ROUTE_SCHEMES or not parsed.hostname:
            return None, None
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port is not None and parsed.port != _ROUTE_DEFAULT_PORTS.get(scheme):
            host = f"{host}:{parsed.port}"
    except ValueError:
        return None, None

    origin = urlunsplit((scheme, host, "", "", ""))
    path = parsed.path
    location = urlunsplit((scheme, host, path, "", "")) if path and path != "/" else origin
    return _middle_ellipsis(origin, max_length), _middle_ellipsis(location, max_length)


# Remote-file transports whose submitted resource is presented by the one
# helper below; SCP/SSH and rsync paths carry no query, FTP/SFTP and the
# WebDAV aliases (HTTP underneath) can.
_REMOTE_FILE_QUERYLESS = frozenset({"scp", "ssh", "rsync", "rsync+ssh"})
_REMOTE_FILE_WITH_QUERY = frozenset({"ftp", "sftp", "webdav", "webdavs", "dav", "davs"})


def safe_original_remote_file_resource(value: object, *, max_length: int | None = 180) -> str | None:
    """Return a remote-file source label: ``scheme://host[:port]/path``, never
    any userinfo. For SCP/SSH the path is exactly as submitted (a raw ``?`` or
    ``*`` there is a file pattern -- these transports have no query); for
    FTP/SFTP a query's presence is kept only as ``?…``, like HTTP. Anything
    unparseable fails closed to ``None``."""
    raw = str(value or "").strip()
    if not raw or any(ord(char) <= 32 or ord(char) == 127 for char in raw):
        return None
    scheme, separator, rest = raw.partition("://")
    scheme = scheme.casefold()
    authority, slash, path = rest.partition("/")
    authority = authority.rpartition("@")[2]
    if not separator or not authority or "#" in authority or "?" in authority:
        return None
    if scheme in _REMOTE_FILE_QUERYLESS:
        if "#" in rest:
            return None
        suffix = slash + path if slash else ""
    elif scheme in _REMOTE_FILE_WITH_QUERY:
        path, _fragment_mark, _fragment = path.partition("#")
        path, query_mark, _query = path.partition("?")
        suffix = (slash + path if slash else "") + ("?…" if query_mark else "")
    else:
        return None
    origin, _location = safe_route_endpoint(f"{scheme}://{authority}", max_length=max_length)
    if origin is None:
        return None
    return _middle_ellipsis(origin + suffix, max_length)


# The canonical safe-resource contract's version. Anything derived from
# ``safe_original_resource_url`` and kept (the rebuildable search projection)
# records it and is rebuilt when it changes; no schema change is needed.
# 2: declared public resource identifiers (``resource_identifiers``).
SAFE_RESOURCE_CONTRACT_VERSION = 2

# Core's own grammar for a declared public identifier, on top of the
# declaring integration's contract: a short opaque token, never an encoded,
# structured or long value.
_IDENTIFIER_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_IDENTIFIER_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_MAX_DECLARED_IDENTIFIERS = 2
# Names that carry credentials or signatures somewhere: never kept, whatever
# a declaration says.
_CREDENTIAL_NAMES = frozenset({
    "token", "access_token", "id_token", "refresh_token", "auth", "authorization", "key", "api_key", "apikey",
    "sig", "signature", "expires", "expiry", "policy", "credential", "credentials", "password", "pass",
    "passwd", "secret", "session", "sid", "se", "sp", "sv", "st", "sr", "skoid", "sktid", "code", "state",
})
_CREDENTIAL_PREFIXES = ("x-amz-", "x-goog-", "x_amz_", "x_goog_")


def _admissible_declaration(declared) -> dict:
    """The declared identifiers core accepts: at most two, each a plain name
    that is no credential name, with a compiled pattern. Anything else
    declares nothing."""
    if not isinstance(declared, dict) or not 0 < len(declared) <= _MAX_DECLARED_IDENTIFIERS:
        return {}
    accepted = {}
    for name, pattern in declared.items():
        if not isinstance(name, str) or not isinstance(pattern, re.Pattern) \
                or _IDENTIFIER_NAME_RE.fullmatch(name) is None:
            return {}
        folded = name.casefold()
        if folded in _CREDENTIAL_NAMES or folded.startswith(_CREDENTIAL_PREFIXES):
            return {}
        accepted[name] = pattern
    return accepted


# The catalog last read and its declaring integrations' callables, so a
# presentation or a search row never walks every integration again.
_DECLARERS: tuple = (None, ())


def _declarers() -> tuple:
    global _DECLARERS
    try:
        from integrations.catalog import definitions
    except Exception:  # noqa: BLE001 -- no catalog: nothing is declared
        return ()
    if _DECLARERS[0] is not definitions:
        _DECLARERS = (definitions, tuple(
            declare for declare in (getattr(definition.presentation, "resource_identifiers", None)
                                    for definition in definitions) if declare is not None))
    return _DECLARERS[1]


def declared_resource_identifiers(raw: str) -> dict:
    """The public resource identifiers the integration that claims ``raw``
    declares for it (``IntegrationPresentation.resource_identifiers``), as
    core admits them; ``{}`` when none does, when more than one does, or when
    the declaration is not admissible. Core never names a provider here."""
    found = []
    for declare in _declarers():
        try:
            declared = declare(raw)
        except Exception:  # noqa: BLE001 -- a declaration that cannot judge declares nothing
            declared = None
        if declared is not None:
            found.append(declared)
    return _admissible_declaration(found[0]) if len(found) == 1 else {}


def _safe_query(query: str, identifiers: dict) -> str:
    """The query part of a safe resource: each declared identifier present
    exactly once, unencoded, its value matching its own contract and core's
    grammar, in the order submitted; ``&…`` when anything else was there;
    ``?…`` alone when nothing is kept. ``""`` without a query."""
    if not query:
        return ""
    segments = query.split("&")
    kept: list[str] = []
    redacted = False
    folded = {name.casefold(): name for name in identifiers}
    counts: dict[str, int] = {}
    for segment in segments:
        name = unquote_plus(segment.partition("=")[0]).casefold()
        if name in folded:
            counts[name] = counts.get(name, 0) + 1
    for segment in segments:
        raw_name, separator, value = segment.partition("=")
        name = folded.get(unquote_plus(raw_name).casefold())
        if (name is not None and counts.get(name.casefold()) == 1 and raw_name == name and separator == "="
                and _IDENTIFIER_VALUE_RE.fullmatch(value) and identifiers[name].fullmatch(value)):
            kept.append(f"{name}={value}")
        else:
            redacted = True
    if not kept:
        return "?…"
    return "?" + "&".join(kept) + ("&…" if redacted else "")


def safe_original_http_resource(value: object, *, max_length: int | None = 180,
                                identifiers: dict | None = None) -> str | None:
    """Return a useful HTTP(S) source label without userinfo, query values, or fragments.

    The caller must supply the durable original user request, never a resolved or
    provider-issued capability. Query presence is retained only as an ellipsis so
    signed/token-bearing values cannot enter browser-facing provenance. The one
    exception is a public resource identifier the claiming integration declares
    (``identifiers``, from ``declared_resource_identifiers``): kept only when
    it is unambiguous and valid, every other query component still redacted.
    """
    raw = str(value or "").strip()
    if not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return None
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.casefold()
        if scheme not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
    except ValueError:
        return None

    path = parsed.path or "/"
    safe = urlunsplit((scheme, host, path, "", ""))
    if parsed.query:
        safe += _safe_query(parsed.query, identifiers or {})
    return _middle_ellipsis(safe, max_length)


# The remote-file request kinds whose original resource is said as an address
# (``safe_original_remote_file_resource``), beside HTTP(S).
REMOTE_FILE_KINDS = frozenset({"ftp", "sftp", "scp", "ssh", "rsync", "rsync+ssh", "webdav", "webdavs", "dav", "davs"})


def safe_original_resource_url(kind: object, raw: object) -> str | None:
    """THE complete safe representation of a request's original resource: the
    link as submitted, by its request ``kind``, through the canonical
    sanitizer, never shortened -- what Details' Original Resource says in
    full and what the Downloads and Activity Log searches match. ``None`` for
    a kind that has no address (a torrent file, a magnet) or a value the
    sanitizer refuses. Userinfo, query and fragment are never part of it,
    except a public identifier the claiming integration declares
    (``declared_resource_identifiers``)."""
    kind = str(kind or "").strip().lower()
    if not isinstance(raw, str):
        return None
    if kind in {"http", "https"}:
        # Only a query can carry a declared identifier: nothing to ask without one.
        declared = declared_resource_identifiers(raw) if "?" in raw else None
        return safe_original_http_resource(raw, max_length=None, identifiers=declared)
    if kind in REMOTE_FILE_KINDS:
        return safe_original_remote_file_resource(raw, max_length=None)
    return None
