"""WS3.1: the configured premium provider priority at the one selection owner.

``IntegrationSettings.preference`` (0 highest .. 100 lowest) reaches the
provider's descriptor (``IntegrationDefinition.build``) and is consumed only by
``IntegrationRegistry._provider_selection``, the one ordering every
resolution, recovery and failover decision reads. It reorders only
comparable providers that have one, inside the positions they hold; the
READY-first cache ordering, explicit choice, the unresolved-entitlement fence
and the request-kind priorities stay as they were.
"""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from integrations.definition import IntegrationSettings
from transfers.applicability import HostClaim, HostClaimScope, ProviderApplicability
from transfers.entitlement import AccountServiceClass, account_entitlements
from transfers.models import AvailabilityState, Capability, IntegrationDescriptor, TransferRequest
from transfers.registry import IntegrationRegistry

MAGNET = TransferRequest("magnet", "magnet:?xt=urn:btih:" + "a" * 40, fingerprint="a" * 40)
HOSTER = TransferRequest("https", "https://hoster.example/f/1", "file.bin")
NZB = TransferRequest("nzb", b"<nzb/>", "posting.nzb")
CLAIM = ProviderApplicability(specialized=True, specialized_hosts=(
    HostClaim("hoster.example", HostClaimScope.DOMAIN, frozenset({"http", "https"})),))
READY, NOT_READY = AvailabilityState.READY, AvailabilityState.NOT_READY
KINDS = ("magnet", "https", "nzb")


class Stub:
    def __init__(self, identity, preference=None, *, request_priority=(), kinds=KINDS, entitled=True):
        self.descriptor = IntegrationDescriptor(identity, identity, frozenset({Capability.RESOLVE}),
                                                frozenset(kinds), True, 0, request_priority, preference=preference)
        self.applicability = CLAIM
        self.entitlements = account_entitlements(
            offered=frozenset(kinds), expected=frozenset(kinds),
            entitled=frozenset(kinds) if entitled else frozenset(), service_class=AccountServiceClass.PREMIUM)
        if entitled is None:
            del self.entitlements
            self.entitlement_for = lambda request: None

    async def resolve(self, request):
        raise AssertionError("ordering only")


class UnknownEntitlement(Stub):
    """A provider whose account truth has not arrived (``RequestEntitlementSource``)."""
    def __init__(self, identity, preference=None):
        super().__init__(identity, preference)
        del self.entitlements

    def entitlement_for(self, request):
        return None


def registry(*providers):
    owner = IntegrationRegistry()
    for provider in providers:
        owner.register_provider(provider)
    return owner


def winner(owner, request, availability=None, **kwargs):
    route = owner.provider_route(request, availability=availability, **kwargs)
    return route.provider.descriptor.id if route.provider else None


def order(owner, request, **kwargs):
    return [provider.descriptor.id for provider in owner.eligible_providers(request, **kwargs)]


def table(ad=0, rd=10, dl=20):
    return registry(Stub("alldebrid", ad), Stub("realdebrid", rd), Stub("debridlink", dl))


@pytest.mark.parametrize("cache, expected", [
    ({"alldebrid": READY, "realdebrid": READY, "debridlink": READY}, "alldebrid"),
    ({"alldebrid": NOT_READY, "realdebrid": READY, "debridlink": READY}, "realdebrid"),
    ({"alldebrid": NOT_READY, "realdebrid": NOT_READY, "debridlink": READY}, "debridlink"),
    ({"alldebrid": NOT_READY, "realdebrid": NOT_READY, "debridlink": NOT_READY}, "alldebrid"),
])
def test_the_task_decision_table(cache, expected):
    """AllDebrid 0, Real-Debrid 10, Debrid-Link 20 on a magnet: READY may take
    precedence; among READY, and among not READY, the lowest number wins."""
    assert winner(table(), MAGNET, cache) == expected


def test_an_unavailable_provider_leaves_the_competition_to_the_next_preference():
    """Row 5: AllDebrid cannot take it (declined / exhausted for this request)."""
    owner = table()
    cache = {"realdebrid": NOT_READY, "debridlink": NOT_READY}
    assert winner(owner, MAGNET, cache, declined=frozenset({"alldebrid"})) == "realdebrid"
    # Failover after an eligible provider's exhaustion follows the same order.
    assert winner(owner, MAGNET, exhausted=frozenset({"alldebrid"})) == "realdebrid"
    assert order(owner, MAGNET, exhausted=frozenset({"alldebrid", "realdebrid"})) == ["debridlink"]


def test_unequal_priorities_reverse_the_established_order_and_equal_ones_keep_it():
    assert order(table(0, 0, 0), MAGNET) == ["alldebrid", "debridlink", "realdebrid"]   # established: identity
    assert order(table(20, 10, 0), MAGNET) == ["debridlink", "realdebrid", "alldebrid"]
    assert order(table(5, 5, 0), MAGNET) == ["debridlink", "alldebrid", "realdebrid"]    # equal tier: identity
    assert order(table(100, 0, 100), HOSTER) == ["realdebrid", "alldebrid", "debridlink"]


def test_cache_among_an_equal_tier_keeps_the_established_tie_break():
    owner = table(10, 10, 0)
    assert winner(owner, MAGNET, {"alldebrid": READY, "realdebrid": READY, "debridlink": NOT_READY}) == "alldebrid"
    assert winner(owner, MAGNET, {"alldebrid": NOT_READY, "realdebrid": READY, "debridlink": NOT_READY}) == "realdebrid"


def test_a_root_outside_cache_ordering_keeps_its_preferred_winner():
    """A hoster root: READY is no evidence there, so it never reorders."""
    assert winner(table(), HOSTER, {"alldebrid": NOT_READY, "realdebrid": READY, "debridlink": READY}) == "alldebrid"


def test_explicit_choice_keeps_its_precedence():
    chosen = TransferRequest("magnet", MAGNET.payload, fingerprint="a" * 40, preferred_provider="debridlink")
    assert winner(table(), chosen, {"alldebrid": READY, "realdebrid": READY, "debridlink": NOT_READY}) == "debridlink"


def test_an_unknown_entitlement_of_the_preferred_winner_stays_premature():
    """The unresolved-entitlement fence holds for the preference's winner: a
    READY lower preference never routes past it."""
    owner = registry(UnknownEntitlement("alldebrid", 0), Stub("realdebrid", 10))
    route = owner.provider_route(MAGNET, availability={"realdebrid": READY})
    assert route.provider is None and route.unresolved == ("alldebrid",)
    # An unknown competitor is never moved ahead by its preference either.
    owner = registry(Stub("alldebrid", 50), UnknownEntitlement("realdebrid", 0))
    assert winner(owner, MAGNET, {"alldebrid": READY}) is None          # its winner is unknown: premature


def test_providers_without_a_preference_keep_their_exact_places():
    """Usenet (no configured priority) and the request-kind priorities: a
    provider set to try before Usenet stays before it, one that is not stays
    after it, whatever their configured numbers."""
    usenet = Stub("usenet", None, kinds=("nzb",))
    before = Stub("torbox", 100, request_priority=(("nzb", 1),))
    after = Stub("premiumize", 0, request_priority=(("nzb", -1),))
    assert order(registry(usenet, before, after), NZB) == ["torbox", "usenet", "premiumize"]
    # Two premium providers both before Usenet: their priorities order them.
    both = Stub("premiumize", 0, request_priority=(("nzb", 1),))
    assert order(registry(usenet, before, both), NZB) == ["premiumize", "torbox", "usenet"]


PREMIUM = ("alldebrid", "debridlink", "premiumize", "realdebrid", "torbox")


@pytest.mark.parametrize("identity", PREMIUM)
def test_each_premium_definition_carries_its_configured_priority(identity):
    definition = importlib.import_module(f"providers.{identity}.definition").definition
    assert definition.provider_preference is True
    built = definition.build(IntegrationSettings(enabled=True, preference=37), SimpleNamespace())
    halves = built if isinstance(built, tuple) else (built,)
    assert {half.descriptor.preference for half in halves} == {37}
    default = definition.build(IntegrationSettings(enabled=True), SimpleNamespace())
    assert {half.descriptor.preference for half in (default if isinstance(default, tuple) else (default,))} == {0}


def test_usenet_and_other_sources_have_none():
    from integrations.usenet.definition import definition as usenet
    from providers.general_http.definition import definition as http
    for definition in (usenet, http):
        assert definition.provider_preference is False
    assert http.build(IntegrationSettings(preference=99), None).descriptor.preference is None


@pytest.mark.parametrize("value", [-1, 101, 1.5, "5", True, None, ""])
def test_the_stored_value_is_a_whole_number_0_to_100(value):
    with pytest.raises(ValidationError):
        IntegrationSettings(preference=value)
    assert IntegrationSettings(preference=0).preference == 0 and IntegrationSettings(preference=100).preference == 100


def test_an_earlier_configuration_without_one_is_0():
    assert IntegrationSettings(**{"enabled": True, "priority": 0, "options": {}}).preference == 0


# ── the canonical Settings path: PATCH /integrations/{id}/configuration ─────────────────────────────

from unittest.mock import patch as _patch

from api import routes
from core.config import AppSettings
from integrations.configuration import normalize_settings, public_integrations
from integrations.configuration_mutation import InvalidIntegrationOptions
from test_settings_namespace_mutation import _application, _settings_with_full_integrations, DEFINITIONS


@pytest.mark.parametrize("value", ["", "7", 1.5, 7.0, -1, 101, True, [3], {"v": 3}])
def test_the_route_refuses_anything_but_a_whole_number_0_to_100(value):
    with pytest.raises(ValidationError):
        routes.IntegrationConfigurationUpdate.model_validate({"preference": value})
    for good in (0, 37, 100):
        assert routes.IntegrationConfigurationUpdate.model_validate({"preference": good}).preference == good


async def _patch_route(current, identity, body):
    application = _application(current)
    saved = {}
    with _patch("api.routes.get_settings", return_value=current), \
         _patch("api.routes.load_settings", return_value=current), \
         _patch("api.routes.save_settings", side_effect=lambda cfg: saved.__setitem__("cfg", cfg)), \
         _patch("api.routes.apply_settings"):
        result = await routes.patch_integration_configuration(
            identity, routes.IntegrationConfigurationUpdate(**body), application=application)
    return result, saved.get("cfg")


@pytest.mark.asyncio
async def test_a_priority_is_saved_alone_and_published():
    current = _settings_with_full_integrations()
    assert public_integrations(current, DEFINITIONS)["alldebrid"]["preference"] == 0     # never stored: 0
    result, saved = await _patch_route(current, "alldebrid", {"preference": 40})
    assert result["preference"] == 40 and saved.integrations["alldebrid"].preference == 40
    assert saved.integrations["alldebrid"].options["api_key"] == "secret-key"            # nothing else touched
    # A later option change keeps it; a later enable change keeps it.
    _result, again = await _patch_route(saved, "alldebrid", {"options": {"rate_limit_per_minute": 30}})
    assert again.integrations["alldebrid"].preference == 40
    _result, toggled = await _patch_route(again, "alldebrid", {"enabled": False})
    assert toggled.integrations["alldebrid"].preference == 40


@pytest.mark.asyncio
async def test_a_service_without_a_priority_refuses_one_and_publishes_none():
    current = _settings_with_full_integrations()
    assert "preference" not in public_integrations(current, DEFINITIONS)["general_http"]
    with pytest.raises(routes.HTTPException) as refused:
        await _patch_route(current, "general_http", {"preference": 5})
    assert refused.value.status_code == 400


@pytest.mark.asyncio
async def test_a_direct_caller_cannot_store_an_out_of_range_value():
    from integrations.configuration_mutation import mutate_integration_configuration
    current = _settings_with_full_integrations()
    store = SimpleNamespace(lock=_lockless, current=lambda: current, load=lambda: current)
    application = _application(current)
    with pytest.raises(InvalidIntegrationOptions):
        await mutate_integration_configuration(
            application, importlib.import_module("providers.alldebrid.definition").definition,
            preference=101, store=store)


from contextlib import asynccontextmanager


@asynccontextmanager
async def _lockless():
    yield


def test_a_saved_document_round_trips_and_an_earlier_one_reads_0():
    """Persistence, restore and reset use the one Settings document: the value
    rides in its integration's namespace; a document (or backup) from before
    it existed has none and reads 0; nothing else changes shape."""
    before = AppSettings.model_validate({"integrations": {"alldebrid": {"enabled": True, "options": {}}}})
    clean = normalize_settings(before, DEFINITIONS)
    assert clean.integrations["alldebrid"].preference == 0
    stored = AppSettings.model_validate(clean.model_dump(mode="json"))
    stored.integrations["alldebrid"] = stored.integrations["alldebrid"].model_copy(update={"preference": 55})
    reloaded = AppSettings.model_validate(json_roundtrip(stored))
    assert reloaded.integrations["alldebrid"].preference == 55
    # A partial namespace written later (no preference) keeps the stored one.
    merged = normalize_settings(AppSettings.model_validate({"integrations": {"alldebrid": {"options": {}}}}),
                                DEFINITIONS, previous=reloaded)
    assert merged.integrations["alldebrid"].preference == 55


def json_roundtrip(settings):
    import json
    return json.loads(json.dumps(settings.model_dump(mode="json")))


def test_a_priority_change_is_named_in_the_configuration_journal():
    from core.config import configuration_changes
    before = normalize_settings(AppSettings.model_validate({"integrations": {"alldebrid": {"options": {}}}}), DEFINITIONS)
    after = before.model_copy(deep=True)
    after.integrations["alldebrid"] = after.integrations["alldebrid"].model_copy(update={"preference": 9})
    changed, toggled = configuration_changes(before, after)
    assert changed == ["integrations.alldebrid.preference"] and toggled == []
