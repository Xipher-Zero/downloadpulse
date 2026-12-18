"""Provider-neutral request applicability parsing and classification."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from ipaddress import ip_address
import re
from typing import Iterable
from urllib.parse import urlsplit

from transfers.models import BITTORRENT_REQUEST_KINDS, TransferRequest
from core.localization import CodedValueError


_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$", re.ASCII)
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)


class ApplicabilityClass(StrEnum):
    STATIC = "static"
    GENERIC = "generic"
    SPECIALIZED = "specialized"


class ApplicabilityReadiness(StrEnum):
    READY = "ready"
    UNRESOLVED = "unresolved"


class AcquisitionScope(StrEnum):
    """The operator's answer when a request names one explicit item inside an
    enclosing collection (``ProviderApplicability.acquisition_scopes``)."""
    ITEM = "item"
    COLLECTION = "collection"


class HostClaimScope(StrEnum):
    EXACT = "exact"
    DOMAIN = "domain"


@dataclass(frozen=True)
class HostClaim:
    host: str
    scope: HostClaimScope = HostClaimScope.EXACT
    schemes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ProviderApplicability:
    """Canonical provider-owned applicability facts available without I/O.

    A URL provider may participate as specialized or generic without exposing
    concrete integration knowledge to the classifier. ``specialized`` declares
    participation in specialized URL applicability competition even when the
    current request has no specialized host match. Readiness is a separate
    dimension: only READY facts make absence of a specialized match authoritative.

    ``conditional``: the claim holds only if the provider's own probe (a
    core-run discovery) proves the resource is its interpretation; positive
    evidence that it is not lets the provider decline after the probe
    (``ResolutionResult.declined``). An unconditional claimant can never yield,
    so within one applicability class conditional claims compete first --
    otherwise they would never get their probe.

    ``specific``: the claim covers only a form of request the provider
    recognized from the request itself, without I/O (a resource format its
    address names), never every request of its schemes. A scheme-wide claim
    would otherwise always take it, so within one class a specific claim
    competes before the unconditional scheme-wide ones (after the conditional
    ones, which need their probe).

    ``collection_authority``: whether a specialized claim on one root speaks
    for the whole submission it arrived in (``IntegrationRegistry
    .collection_route_authority``). The default -- every claimant that does
    not say otherwise -- keeps that meaning. ``False`` declares a claim that
    speaks only for the object it names: it still takes that root through the
    ordinary specialized competition, but says nothing about the independent
    roots submitted beside it, which keep their own claimants.

    ``acquisition_scopes``: the request names one explicit item inside an
    enclosing collection, and the operator must choose which to acquire --
    ``(scope, label)`` pairs over ``"item"`` and ``"collection"``, the label in
    the provider's own words. Empty (the default) asks nothing: an ordinary
    item, or a collection with no explicit item in it.

    ``names_collection``: the request itself names a collection (a playlist,
    with no explicit item in it) whose members the provider discovers at
    resolution. A pure declaration of what the address names, for the
    operator's submission intent (``IntegrationRegistry.names_collection``);
    it changes no routing and no resolution.

    ``member_hosts``: claims on an address the provider produces itself, as a
    member of a resource it decomposes (``Manifest.manifest``) -- never a link
    anyone submits. Core holds them only for a request that provider's own
    manifest produced (``TransferRequest.producer``, stamped by core): there they
    join ``specialized_hosts`` with READY readiness (the provider's own
    address needs no host truth); for anything else -- a submission, a client
    or edge request, another integration's member (a metalink's, say) -- core
    drops them, and the request meets exactly the provider's other facts, as
    any ordinary link does (``IntegrationRegistry._applicability_for``).
    """

    generic_schemes: frozenset[str] = frozenset()
    specialized_hosts: tuple[HostClaim, ...] = ()
    specialized: bool = False
    readiness: ApplicabilityReadiness = ApplicabilityReadiness.READY
    conditional: bool = False
    specific: bool = False
    collection_authority: bool = True
    acquisition_scopes: tuple[tuple[str, str], ...] = ()
    names_collection: bool = False
    member_hosts: tuple[HostClaim, ...] = ()

    @property
    def is_specialized(self) -> bool:
        return self.specialized or bool(self.specialized_hosts)


@dataclass(frozen=True)
class ProviderApplicabilityInput:
    provider_id: str
    request_types: frozenset[str]
    enabled: bool = True
    applicability: ProviderApplicability | None = None


@dataclass(frozen=True)
class UrlApplicabilityView:
    """Normalized routing-only URL components; the transfer endpoint stays untouched."""

    scheme: str
    hostname: str
    port: int | None
    is_ip: bool


@dataclass(frozen=True)
class ApplicabilityMatch:
    provider_id: str
    classification: ApplicabilityClass
    conditional: bool = False
    specific: bool = False
    collection_authority: bool = True


@dataclass(frozen=True)
class ApplicabilityAssessment:
    """One authoritative classification result plus unresolved specialized owners.

    ``held_generic``: the generic claimants this classification did not
    select because a specialized match or unresolved specialized readiness
    holds the request -- a fact of the classification itself, so a routing
    trace can state it without classifying again."""

    matches: tuple[ApplicabilityMatch, ...] = ()
    unresolved_specialized: tuple[str, ...] = ()
    held_generic: tuple[str, ...] = ()


class ApplicabilityUnresolved(Exception):
    """Initial provider competition cannot yet make an authoritative decision."""

    def __init__(self, provider_ids: Iterable[str]):
        self.provider_ids = tuple(dict.fromkeys(str(item) for item in provider_ids if item))
        super().__init__("Specialized provider applicability is unresolved")


def _normalize_scheme(value: str) -> str:
    scheme = str(value or "").strip().casefold()
    if not _SCHEME_RE.fullmatch(scheme):
        raise CodedValueError("Invalid URL scheme", code="link.scheme_invalid")
    return scheme


def _normalize_hostname(value: str) -> tuple[str, bool]:
    raw = str(value or "").strip().rstrip(".")
    if not raw:
        raise CodedValueError("URL hostname is missing", code="link.host_missing")

    candidate = raw.strip("[]")
    try:
        address = ip_address(candidate)
    except ValueError:
        try:
            ascii_host = candidate.encode("idna").decode("ascii").casefold()
        except UnicodeError as exc:
            raise CodedValueError("Invalid internationalized hostname", code="link.idn_invalid") from exc
        if len(ascii_host) > 253:
            raise CodedValueError("Hostname is too long", code="link.host_too_long")
        labels = ascii_host.split(".")
        if any(not label or len(label) > 63 or not _DNS_LABEL_RE.fullmatch(label) for label in labels):
            raise CodedValueError("Invalid DNS hostname", code="link.host_invalid")
        return ascii_host, False
    return address.compressed.casefold(), True


def parse_url_applicability(request: TransferRequest) -> UrlApplicabilityView | None:
    """Return a normalized URL view, or None when the request is not URL-shaped."""

    if not isinstance(request, TransferRequest) or not isinstance(request.payload, str):
        return None

    raw = request.payload
    try:
        parsed = urlsplit(raw)
    except (TypeError, ValueError):
        return None

    explicit_scheme = str(parsed.scheme or "")
    kind = str(request.kind or "").casefold()
    if not explicit_scheme:
        return None

    try:
        scheme = _normalize_scheme(explicit_scheme)
    except ValueError:
        return None
    if scheme != kind:
        return None

    try:
        hostname_value = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if hostname_value is None:
        return None

    try:
        hostname, is_ip = _normalize_hostname(hostname_value)
    except ValueError:
        return None

    return UrlApplicabilityView(scheme, hostname, port, is_ip)


def _normalized_claim(claim: HostClaim) -> tuple[str, bool, frozenset[str]] | None:
    if not isinstance(claim, HostClaim):
        return None
    try:
        host, is_ip = _normalize_hostname(claim.host)
        schemes = frozenset(_normalize_scheme(item) for item in claim.schemes)
    except (TypeError, ValueError):
        return None
    return host, is_ip, schemes


def _specialized_match(view: UrlApplicabilityView, claim: HostClaim) -> bool:
    normalized = _normalized_claim(claim)
    if normalized is None:
        return False
    claim_host, claim_is_ip, schemes = normalized
    if schemes and view.scheme not in schemes:
        return False
    if claim.scope == HostClaimScope.EXACT:
        return view.hostname == claim_host
    if claim.scope != HostClaimScope.DOMAIN:
        return False
    if view.is_ip or claim_is_ip:
        return False
    return view.hostname == claim_host or view.hostname.endswith("." + claim_host)


def _generic_match(
    view: UrlApplicabilityView,
    item: ProviderApplicabilityInput,
) -> bool:
    facts = item.applicability
    if facts is None:
        # Applicability is an explicit provider contract. Missing facts must not
        # be reinterpreted from request_types, which would create a second URL
        # classifier and let undeclared providers enter generic competition.
        return False
    try:
        schemes = {_normalize_scheme(scheme) for scheme in facts.generic_schemes}
    except (TypeError, ValueError):
        return False
    return view.scheme in schemes


def assess_provider_applicability(
    request: TransferRequest,
    providers: Iterable[ProviderApplicabilityInput],
) -> ApplicabilityAssessment:
    """Classify enabled providers and preserve unresolved specialized readiness."""

    inputs = tuple(
        item for item in providers
        if item.enabled and request.kind in item.request_types
    )
    if not inputs:
        return ApplicabilityAssessment()

    if request.kind in BITTORRENT_REQUEST_KINDS:
        return ApplicabilityAssessment(tuple(
            ApplicabilityMatch(item.provider_id, ApplicabilityClass.STATIC)
            for item in inputs
        ))

    view = parse_url_applicability(request)
    if view is None:
        # Non-URL forms retain explicit static request-type capability semantics.
        # Missing applicability facts are not a compatibility signal: providers
        # must opt into this opaque/static path with ProviderApplicability().
        kind = str(request.kind or "").casefold()
        payload_marks_url = (
            isinstance(request.payload, str)
            and request.payload.lstrip().casefold().startswith(kind + ":")
        )
        declared = tuple(item for item in inputs if item.applicability is not None)
        explicit_url_kind = payload_marks_url or any(
            kind in {
                str(scheme).casefold() for scheme in item.applicability.generic_schemes
            }
            or any(
                kind in {str(scheme).casefold() for scheme in claim.schemes}
                for claim in item.applicability.specialized_hosts
            )
            for item in declared
        )
        if explicit_url_kind:
            return ApplicabilityAssessment()
        return ApplicabilityAssessment(tuple(
            ApplicabilityMatch(item.provider_id, ApplicabilityClass.STATIC)
            for item in declared
        ))

    specialized: list[ApplicabilityMatch] = []
    generic: list[ApplicabilityMatch] = []
    unresolved_specialized: list[str] = []
    for item in inputs:
        facts = item.applicability
        if facts is None:
            continue
        if facts.is_specialized and facts.readiness == ApplicabilityReadiness.UNRESOLVED:
            unresolved_specialized.append(item.provider_id)
            continue
        if any(_specialized_match(view, claim) for claim in facts.specialized_hosts):
            specialized.append(
                ApplicabilityMatch(item.provider_id, ApplicabilityClass.SPECIALIZED, facts.conditional, facts.specific,
                                   facts.collection_authority)
            )
        elif _generic_match(view, item):
            generic.append(ApplicabilityMatch(item.provider_id, ApplicabilityClass.GENERIC, facts.conditional,
                                              facts.specific))

    # An authoritative specialized match can proceed through the established
    # same-class policy. Otherwise any unresolved specialized competitor makes
    # generic fallback (or terminal unsupported) premature.
    held_generic = tuple(match.provider_id for match in generic)
    if specialized:
        return ApplicabilityAssessment(tuple(specialized), tuple(unresolved_specialized), held_generic)
    if unresolved_specialized:
        return ApplicabilityAssessment((), tuple(unresolved_specialized), held_generic)
    return ApplicabilityAssessment(tuple(generic))


def classify_provider_applicability(
    request: TransferRequest,
    providers: Iterable[ProviderApplicabilityInput],
) -> tuple[ApplicabilityMatch, ...]:
    """Compatibility view of the canonical readiness-aware assessment."""

    return assess_provider_applicability(request, providers).matches
