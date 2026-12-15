"""AllDebrid registration and provider-owned settings schema."""
from pydantic import BaseModel, Field

from core.branding import APP_SHORT_NAME
from integrations.definition import (
    IntegrationDefinition, IntegrationPresentation, VerificationSubject,
)
from transfers.applicability import ProviderApplicability


class AllDebridOptions(BaseModel):
    api_key: str = Field(default="", repr=False)
    agent: str = APP_SHORT_NAME
    rate_limit_per_minute: int = Field(default=60, ge=0, le=600)
    # "Prepare Backup Torrents": whether AllDebrid may also add a magnet or
    # torrent as a backup source while another provider delivers it, and keep
    # its own torrent as one when a route moves away from it. On by default; a
    # saved choice (on or off) is kept. Every such magnet occupies one of
    # AllDebrid's active slots, which primary work takes back when it needs one.
    prepare_backup_torrents: bool = True
    # "Import Downloads Started Elsewhere": whether this installation adds
    # the account's downloads it did not start itself (another installation,
    # the service's website, another app) as its own transfers when the
    # inventory scan finds them. Off by default (1.0.9).
    # 1.0.9: off unless the person turns it on, under a new name. It was
    # import_account_downloads, on by default from 1.0.5: every installation that
    # saved this service since holds an "on" nobody chose. That key is no longer
    # read (an unknown option is dropped), so it reads off everywhere, a restored
    # older configuration too, and a choice made from 1.0.9 on is kept.
    import_started_elsewhere: bool = False
    # "Maximum Active Torrents": the operator's own ceiling. Absent (None)
    # follows AllDebrid's documented maximum; a value can only lower it.
    max_active_torrents: int | None = Field(default=None, ge=1, le=30)


_LEGACY_AGENT_IDENTITIES = frozenset({
    "ACDC",
    "AllDebrid Control & Download Center",
    "AllDebrid-Client",
    "AllDebrid-Torrent-Client",
})


def _upgrade_legacy_options(legacy: dict, existing: dict) -> dict:
    """Replace a pre-DownloadPulse application identity carried by legacy input."""
    upgraded = dict(legacy)
    if upgraded.get("agent") in _LEGACY_AGENT_IDENTITIES:
        upgraded["agent"] = APP_SHORT_NAME
    return upgraded


def canonical_options(settings) -> AllDebridOptions:
    """Decode the canonical ``integrations.alldebrid`` namespace of ``settings``."""
    entry = (getattr(settings, "integrations", None) or {}).get("alldebrid")
    return AllDebridOptions(**(getattr(entry, "options", None) or {}))


def _verification_subjects(options: AllDebridOptions):
    """What the AllDebrid connection Test actually proves.

    It authenticates the account credential under the application identity the
    request is made with, and that is the whole of it. Local request rate
    limiting decides nothing about whether the credential authenticates, so a
    change to it must not revoke a proof that it was never part of.

    One subject: the account is either reachable with this credential or it is
    not. With no credential there is nothing to have proven.
    """
    api_key = str(options.api_key or "").strip()
    if not api_key:
        return ()
    return (VerificationSubject("credential", {"api_key": api_key,
                                               "agent": str(options.agent or "")}),)


def build(options, environment):
    from integrations.account_entitlement import AccountEntitlementMaintenance
    from integrations.runtime_state import ProviderRuntimeStateStore, ScopedRuntimeStateStore, credential_scope
    from providers.alldebrid.account import AllDebridAccountTranslation
    from providers.alldebrid.provider import AllDebridProvider
    provider = AllDebridProvider(
        options.api_key, options.agent,
        rate_limit_per_minute=options.rate_limit_per_minute,
        prepare_backup_torrents=options.prepare_backup_torrents,
        max_active_torrents=options.max_active_torrents,
    )
    # URL applicability is populated from AllDebrid's persisted/native host
    # inventory. Magnet/torrent remain neutral descriptor request-type claims.
    provider.applicability = ProviderApplicability()
    # Account truth is the connected account's, scoped to its API key, so a
    # replaced key never inherits what the previous account was entitled to.
    commands = getattr(environment, "commands", None)
    provider.account = AccountEntitlementMaintenance(
        provider, AllDebridAccountTranslation(provider.client),
        ScopedRuntimeStateStore(ProviderRuntimeStateStore(), credential_scope("alldebrid", options.api_key)),
        integration_id="alldebrid",
        notify=getattr(commands, "notify_applicability_changed", None),
        notify_status=getattr(commands, "notify_status_changed", None))
    provider.lifecycle = provider.account
    provider.imports_account_inventory = options.import_started_elsewhere
    return provider


definition = IntegrationDefinition(
    "alldebrid", "provider", "AllDebrid", AllDebridOptions, build,
    secret_fields=frozenset({"api_key"}),
    ownership_fields=frozenset({"api_key"}),
    legacy_fields=(("alldebrid_api_key", "api_key"), ("alldebrid_agent", "agent"),
                   ("alldebrid_rate_limit_per_minute", "rate_limit_per_minute")),
    legacy_upgrade=_upgrade_legacy_options,
    required_options=frozenset({"api_key"}),
    # Participates only once an operator turns it on, as every premium service.
    default_enabled=False,
    verification_subjects=_verification_subjects,
    presentation=IntegrationPresentation(
        status_name="AllDebrid",
        acquisition_method="Debrid",
        premium=True,
        status_endpoint="/integration-status/alldebrid",
        display_order=10,
        status_tier="premium_service",
        status_tier_label="Premium Services",
        standard_status_tier="general_family",
        standard_status_tier_label="Standard Services",
    ),
    # A premium provider: its preference among comparable providers is the operator's.
    provider_preference=True,
)
