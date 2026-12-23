"""DownloadPulse access control: the ONE authorization policy.

Four fixed roles each hold a fixed set of capabilities (``ROLE_CAPABILITIES``).
Every registered HTTP action is classified exactly once, by the endpoint that
serves it, in ``ACTIONS``; ``authorize_request`` -- installed once as the
application's dependency -- evaluates every routed request against it, so an
action nobody classified is denied (``403``), never admitted. Paths that are
not routed actions (the static interface, the API documentation) are
evaluated by the authentication boundary against the same table
(``non_route_capability``).

``401`` means no valid credential; ``403`` means an authenticated principal
whose role does not hold the capability.

Destructive transfer actions additionally require that the caller owns every
outstanding demand the transfer's work serves (``destruction_precondition``):
an Admin may destroy anything; a User only work nobody else still needs. The
demand a User was authorized against travels with the act to the transfer
core, which re-checks it inside the very transaction that commits the act
(``TransferRepository.hold_demand``), so demand arriving in between is never
destroyed.
"""
from __future__ import annotations

from enum import StrEnum

from fastapi import HTTPException, Request

from auth.accounts import Role
from auth.models import Principal
from core.display_errors import DisplayError


class Capability(StrEnum):
    PUBLIC = "public"                      # no credential needed
    SESSION = "session"                    # the caller's own session / identity
    INTERFACE = "interface"                # the browser interface itself
    TRANSFERS_READ = "transfers.read"      # Dashboard, Downloads, Details, live stream
    # The aggregate status counters (/api/stats): counts and totals only, no
    # transfer, request or account detail -- what an external dashboard (for
    # example Homepage's customapi widget) reads with an Integration token.
    STATISTICS_SUMMARY = "statistics.summary"
    STATISTICS_READ = "statistics.read"
    TRANSFERS_SUBMIT = "transfers.submit"
    TRANSFERS_OPERATE = "transfers.operate"  # pause, resume, retry, queue, priority, input, dismiss a selection
    TRANSFERS_DESTROY = "transfers.destroy"  # delete, cancel, block, choose files, candidate/route switch (+ ownership)
    DEMAND_OWN = "demand.own"              # list and withdraw one's own demand
    DEMAND_ANY = "demand.any"              # list and withdraw anyone's demand
    METRICS_READ = "metrics.read"          # Prometheus scrape
    ADMINISTER = "administer"              # configuration, accounts, maintenance, diagnostics, global controls
    # A standard User's OWN notification configuration and its Tests. Admin
    # deliberately does not hold it: the global Notifications already cover
    # every Admin request, and a second personal Admin configuration would
    # only duplicate them.
    NOTIFICATIONS_SELF = "notifications.self"
    # The native external-client API (``api.external_routes``): an
    # Integration token's OWN external jobs -- submit, inspect, withdraw,
    # acknowledge a delivery, request advisory pause/resume -- each further
    # fenced to the token's client binding. It never reads or operates a
    # transfer. Admin deliberately does not hold it: an Admin session is no
    # external client, and administers clients through tokens and profiles.
    EXTERNAL_CLIENT = "external.client"
    # A person connecting browsers to their own account: approving a pairing
    # (``auth.browser_pairing``) and listing or disconnecting their own
    # browser tokens. Held by every role that may submit downloads, through a
    # signed-in person only -- no token kind holds it.
    BROWSERS_OWN = "browsers.own"
    # The browser-client API (``api.browser_routes``): the ONLY capability a
    # browser token carries (``capabilities``), whatever its account's role,
    # and one no role holds -- so no session reaches it and no browser token
    # reaches anything else.
    BROWSER_CLIENT = "browser.client"


_HUMAN = frozenset({Capability.SESSION, Capability.INTERFACE, Capability.TRANSFERS_READ,
                    Capability.STATISTICS_SUMMARY, Capability.STATISTICS_READ})
ROLE_CAPABILITIES: dict[Role, frozenset[Capability]] = {
    Role.ADMIN: frozenset(Capability) - {Capability.PUBLIC, Capability.NOTIFICATIONS_SELF,
                                         Capability.EXTERNAL_CLIENT, Capability.BROWSER_CLIENT},
    Role.USER: _HUMAN | {Capability.TRANSFERS_SUBMIT, Capability.TRANSFERS_OPERATE,
                         Capability.TRANSFERS_DESTROY, Capability.DEMAND_OWN, Capability.NOTIFICATIONS_SELF,
                         Capability.BROWSERS_OWN},
    Role.READONLY: _HUMAN,
    Role.INTEGRATION: frozenset({Capability.SESSION, Capability.TRANSFERS_SUBMIT, Capability.DEMAND_OWN,
                                 Capability.METRICS_READ, Capability.STATISTICS_SUMMARY,
                                 Capability.EXTERNAL_CLIENT}),
}


_BROWSER_TOKEN = frozenset({Capability.BROWSER_CLIENT})


def capabilities(principal: Principal | None) -> frozenset[Capability]:
    # A browser token's authority REPLACES its account's role: a browser on an
    # Admin account is still only a browser client (``resolve_token`` already
    # admitted only an active Admin or User account's browser token).
    if getattr(principal, "credential_kind", "") == "browser":
        return _BROWSER_TOKEN
    try:
        role = Role(str(getattr(principal, "role", "") or ""))
    except ValueError:
        return frozenset()
    return ROLE_CAPABILITIES[role]


def permits(principal: Principal | None, capability: Capability) -> bool:
    return capability is Capability.PUBLIC or capability in capabilities(principal)


def account_permits(principal: Principal | None, capability: Capability) -> bool:
    """What the principal's ACCOUNT's role permits, whatever token carried the
    request. Never a route's authority (a browser token reaches only the
    browser client, ``capabilities``): it answers what the person a browser
    acts for may do with that browser's own downloads -- Pause and Resume them
    as they could in DownloadPulse (operator, 2026-11-22)."""
    try:
        role = Role(str(getattr(principal, "role", "") or ""))
    except ValueError:
        return False
    return capability is Capability.PUBLIC or capability in ROLE_CAPABILITIES[role]


_P, _S, _I = Capability.PUBLIC, Capability.SESSION, Capability.INTERFACE
_R, _ST = Capability.TRANSFERS_READ, Capability.STATISTICS_READ
_SUB, _OP, _DES = Capability.TRANSFERS_SUBMIT, Capability.TRANSFERS_OPERATE, Capability.TRANSFERS_DESTROY
_DEM, _MET, _A = Capability.DEMAND_OWN, Capability.METRICS_READ, Capability.ADMINISTER
_NS = Capability.NOTIFICATIONS_SELF
_EXT = Capability.EXTERNAL_CLIENT
_BOWN, _BCL = Capability.BROWSERS_OWN, Capability.BROWSER_CLIENT

# Every routed action, by the endpoint that serves it (``module.function``).
# A route test compares this table with the live route table both ways.
ACTIONS: dict[str, Capability] = {
    # Authentication boundary and the caller's own identity.
    "api.auth_routes.public_auth_status": _P,
    "api.auth_routes.login_page": _P,
    "api.auth_routes.password_login": _P,
    "api.auth_routes.oidc_start": _P,
    "api.auth_routes.oidc_callback": _P,
    "api.auth_config_routes.pending_aware_oidc_callback": _P,
    "api.auth_routes.application_javascript_bundle": _I,
    "api.auth_routes.theme_bootstrap_script": _I,
    "api.auth_routes.locale_catalog_script": _I,
    # The shell at a page's own address, as the interface "/" is.
    "main.application_shell": _I,
    "api.auth_routes.auth_session_status": _S,
    "api.auth_routes.logout": _S,
    "api.account_routes.change_own_password": _S,
    "api.account_routes.set_own_first_password": _S,
    "api.account_routes.clear_own_standalone_password": _A,
    "api.account_routes.change_own_display_name": _S,
    "api.account_routes.own_account": _S,
    "api.account_routes.change_own_actual_name": _S,
    "api.account_routes.record_own_email": _S,
    # The signed-in human account's own appearance (never another's).
    "api.account_routes.own_appearance": _I,
    "api.account_routes.update_own_appearance": _I,
    # Its own Easy or Advanced presentation; while sign-in is off, the default
    # Admin's, which every request acts as then.
    "api.account_routes.own_presentation": _I,
    "api.account_routes.choose_own_presentation": _I,
    # Its own interface language, owned as its presentation is.
    "api.account_routes.own_locale": _I,
    "api.account_routes.choose_own_locale": _I,
    # The installation's default language: read and set by an Admin.
    "api.account_routes.default_locale": _A,
    "api.account_routes.choose_default_locale": _A,
    # The installation's login appearance: read and published by an Admin.
    "api.account_routes.login_appearance": _A,
    "api.account_routes.publish_login_appearance": _A,
    # The setup wizard's lifecycle (``api.setup_routes``): an Admin's -- while
    # no sign-in is enabled, the default Admin every request acts as. The
    # named Administrator further admits the open principal alone.
    "api.setup_routes.setup_state": _A,
    "api.setup_routes.advance_initial_setup": _A,
    "api.setup_routes.establish_setup_administrator": _A,
    "api.setup_routes.establish_setup_password": _A,
    "api.setup_routes.finish_initial_setup": _A,
    "api.setup_routes.continue_own_rerun": _A,
    "api.setup_routes.end_own_rerun": _A,
    # A User's own notification configuration (never the global one).
    "api.account_routes.own_notifications": _NS,
    "api.account_routes.update_own_notifications": _NS,
    "api.account_routes.test_own_discord": _NS,
    "api.account_routes.send_own_report": _NS,
    # Authentication configuration and accounts.
    "api.auth_config_routes.get_authentication_config": _A,
    "api.auth_config_routes.update_authentication_config": _A,
    "api.auth_config_routes.get_oidc_runtime_status": _A,
    "api.auth_config_routes.verify_pending_oidc_configuration": _A,
    "api.auth_config_routes.change_deployment_type": _A,
    "api.account_routes.list_accounts": _A,
    "api.account_routes.create_account": _A,
    "api.account_routes.update_account": _A,
    "api.account_routes.delete_account": _A,
    "api.account_routes.merge_account": _A,
    "api.account_routes.reset_account_password": _A,
    "api.account_routes.rename_account_username": _A,
    "api.account_routes.account_impact": _A,
    "api.account_routes.list_account_tokens": _A,
    "api.account_routes.create_account_token": _A,
    "api.account_routes.revoke_account_token": _A,
    # Submitter demand.
    "api.account_routes.list_requests": _DEM,
    "api.account_routes.withdraw_request": _DEM,
    # The native external-client API: the client's own jobs only.
    # Browser pairing and connected browsers (``api.browser_routes``). Starting
    # and polling a pairing need no credential (the poll's secret device code
    # is the proof); approving one and managing one's own browsers need a
    # signed-in person; the browser-client API needs a browser token.
    "api.browser_routes.start_browser_pairing": _P,
    "api.browser_routes.poll_browser_pairing": _P,
    # A secure pairing (AC-01): the device code is the proof, as for the poll.
    "api.browser_routes.browser_pairing_key": _P,
    "api.browser_routes.browser_pairing_confirm": _P,
    "api.browser_routes.browser_pairing_cancel": _P,
    # Securing an existing connection, and a secured connection's single-use nonces.
    "api.browser_routes.browser_trust_start": _BCL,
    "api.browser_routes.browser_trust_key": _BCL,
    "api.browser_routes.browser_trust_confirm": _BCL,
    "api.browser_routes.browser_trust_cancel": _BCL,
    "api.browser_routes.browser_trust_nonce": _BCL,
    # A connected browser's check that this is the server that issued its token,
    # made before it sends the token: no credential, the proof is the answer.
    "api.browser_routes.prove_browser_identity": _P,
    "api.browser_routes.pending_browser_pairing": _BOWN,
    "api.browser_routes.approve_browser_pairing": _BOWN,
    "api.browser_routes.deny_browser_pairing": _BOWN,
    "api.browser_routes.list_own_browsers": _BOWN,
    "api.browser_routes.disconnect_own_browser": _BOWN,
    "api.browser_routes.list_all_browser_tokens": _A,
    "api.browser_routes.browser_session": _BCL,
    "api.browser_routes.browser_links_intent": _BCL,
    "api.browser_routes.disconnect_this_browser": _BCL,
    "api.browser_routes.show_application": _BCL,
    "api.browser_routes.submit_browser_job": _BCL,
    "api.browser_routes.list_browser_jobs": _BCL,
    "api.browser_routes.browser_telemetry": _BCL,
    "api.browser_routes.get_browser_job": _BCL,
    "api.browser_routes.withdraw_browser_job": _BCL,
    "api.browser_routes.request_browser_control": _BCL,
    "api.browser_routes.get_browser_job_selection": _BCL,
    "api.browser_routes.choose_browser_job_selection": _BCL,
    "api.browser_routes.get_browser_job_input": _BCL,
    "api.browser_routes.answer_browser_job_input": _BCL,
    "api.browser_routes.browser_queue_order": _BCL,
    "api.browser_routes.rearrange_browser_queue": _BCL,
    "api.external_routes.external_capabilities": _EXT,
    "api.external_routes.submit_external_job": _EXT,
    "api.external_routes.list_external_jobs": _EXT,
    "api.external_routes.get_external_job": _EXT,
    "api.external_routes.withdraw_external_job": _EXT,
    "api.external_routes.request_external_control": _EXT,
    "api.external_routes.get_external_delivery": _EXT,
    "api.external_routes.acknowledge_external_delivery": _EXT,
    # The SABnzbd download-client dialect for *arr: a translation over the
    # same external-client operations, nothing more.
    "api.arr_sabnzbd.sabnzbd_api": _EXT,
    # The qBittorrent download-client dialect for *arr (Bearer only): the
    # same translation, nothing more.
    "api.arr_qbittorrent.qbittorrent_api": _EXT,
    # External delivery profiles: configuration.
    "api.external_routes.get_external_profiles": _A,
    "api.external_routes.put_external_profiles": _A,
    "api.external_routes.get_external_profile_dependents": _A,
    # Public liveness and installation facts.
    "api.routes.health_check": _P,
    "api.routes.get_version_ep": _P,
    "api.routes.serve_avatar": _P,
    # The latest release: only an Admin can act on an update (WS27).
    "api.routes.version_check": _A,
    "api.routes.get_changelog": _I,
    "api.settings_validation_routes.get_bundled_legal_document": _I,
    # Transfers: read.
    "api.operational_downloads.list_operational_torrents": _R,
    "api.operational_downloads.list_transfer_files": _R,
    "api.operational_downloads.read_root_route": _R,
    "api.operational_downloads.read_transfer_route": _R,
    "api.operational_downloads.preview_artifact_candidate": _R,
    "api.routes.get_torrent": _R,
    "api.routes.torrent_files_preview": _R,
    "api.routes.events_stream": _R,
    "api.file_selection_routes.list_file_selection_offers": _R,
    "api.file_selection_routes.get_file_selection": _R,
    # Statistics.
    "api.routes.get_stats": Capability.STATISTICS_SUMMARY,
    "api.routes.get_stats_detail": _ST,
    "api.routes.get_comprehensive_stats": _ST,
    "api.routes.list_stats_snapshots": _ST,
    "api.routes.export_stats": _ST,
    "api.routes.get_execution_throughput": _ST,
    "api.routes.prometheus_metrics": _MET,
    # Transfers: submit.
    "api.routes.add_magnet": _SUB,
    "api.routes.add_torrent_file": _SUB,
    "api.routes.add_usenet_file": _SUB,
    "api.routes.add_usenet_link": _SUB,
    "api.routes.add_multimeta_file": _SUB,
    "api.routes.add_debrid_links": _SUB,
    "api.routes.links_submission_intent": _SUB,
    "api.routes.add_link_file": _SUB,
    # Transfers: ordinary operation (any transfer; core behaviour unchanged).
    "api.routes.retry_torrent": _OP,
    "api.routes.pause_torrent": _OP,
    "api.routes.resume_torrent": _OP,
    "api.routes.set_torrent_label": _OP,
    "api.routes.set_torrent_priority": _OP,
    "api.routes.move_to_top": _OP,
    "api.routes.submit_transfer_input": _OP,
    # Quick Add's duplicate preview: an interactive submitter's tool. It reads
    # every transfer, so it is not Integration's, and ReadOnly has no Quick Add.
    "api.routes.check_torrent_duplicate": _OP,
    "api.routes.bulk_action": _OP,  # each target re-evaluated; delete needs TRANSFERS_DESTROY
    # Dismissing keeps every file (the default ALL), depriving no one.
    "api.file_selection_routes.dismiss_file_selection": _OP,
    # Show in folder, in the desktop window (always Standalone: its one person).
    "api.routes.desktop_reveal": _OP,
    "api.routes.desktop_update_download": _A,
    # Transfers: destructive (ownership of every affected demand required).
    "api.routes.delete_torrent": _DES,
    "api.routes.cancel_torrent": _DES,
    "api.routes.block_file": _DES,
    # Choosing files can leave out files another account's request still
    # needs, exactly as blocking one does.
    "api.file_selection_routes.confirm_file_selection": _DES,
    "api.operational_downloads.activate_artifact_candidate": _DES,
    "api.operational_downloads.replace_root_route": _DES,
    "api.operational_downloads.switch_transfer_route": _DES,
    # Everything below is Admin: configuration, services and engines,
    # diagnostics, the Activity Log, global and executor-level controls,
    # backups and maintenance.
    "api.operational_downloads.count_activity_events": _A,
    "api.operational_downloads.list_activity_events": _A,
    "api.executor_work.list_executor_work": _A,
    "api.executor_work.control_executor_work": _A,
    "api.storage_health_routes.storage_health": _A,
    "api.settings_validation_routes.get_extraction_passwords": _A,
    "api.settings_validation_routes.browse_directories": _A,
    "api.settings_validation_routes.get_alldebrid_runtime_status": _A,
    "api.settings_validation_routes.validate_alldebrid": _A,
    "api.settings_validation_routes.get_realdebrid_runtime_status": _A,
    "api.settings_validation_routes.validate_realdebrid": _A,
    "api.settings_validation_routes.get_realdebrid_authorization": _A,
    "api.settings_validation_routes.start_realdebrid_authorization": _A,
    "api.settings_validation_routes.poll_realdebrid_authorization": _A,
    "api.settings_validation_routes.cancel_realdebrid_authorization": _A,
    "api.settings_validation_routes.disconnect_realdebrid": _A,
    "api.settings_validation_routes.get_torbox_runtime_status": _A,
    "api.settings_validation_routes.validate_torbox": _A,
    "api.settings_validation_routes.get_torbox_authorization": _A,
    "api.settings_validation_routes.start_torbox_authorization": _A,
    "api.settings_validation_routes.poll_torbox_authorization": _A,
    "api.settings_validation_routes.cancel_torbox_authorization": _A,
    "api.settings_validation_routes.disconnect_torbox": _A,
    "api.settings_validation_routes.get_debridlink_runtime_status": _A,
    "api.settings_validation_routes.validate_debridlink": _A,
    "api.settings_validation_routes.get_premiumize_runtime_status": _A,
    "api.settings_validation_routes.validate_premiumize": _A,
    "api.settings_validation_routes.validate_discord": _A,
    "api.settings_validation_routes.send_statistics_report": _A,
    "api.settings_validation_routes.get_media_runtime_status": _A,
    "api.settings_validation_routes.get_usenet_runtime_status": _A,
    "api.settings_validation_routes.test_usenet_server": _A,
    "api.settings_validation_routes.test_usenet_integration": _A,
    "api.settings_validation_routes.get_usenet_configuration_drift": _A,
    "api.routes.get_settings_ep": _A,
    "api.routes.update_settings": _A,
    "api.routes.upload_avatar": _A,
    "api.routes.test_alldebrid": _A,
    "api.routes.test_aria2": _A,
    "api.routes.run_aria2_housekeeping_ep": _A,
    "api.routes.aria2_runtime_status": _A,
    "api.routes.aria2_global_stat": _A,
    "api.routes.aria2_runtime_start": _A,
    "api.routes.aria2_runtime_stop": _A,
    "api.routes.aria2_runtime_restart": _A,
    "api.routes.aria2_runtime_apply": _A,
    "api.routes.aria2_downloads": _A,
    "api.routes.aria2_download_action": _A,
    "api.routes.aria2_get_global_options": _A,
    "api.routes.aria2_set_global_options": _A,
    "api.routes.import_existing": _A,
    "api.routes.diagnose_torrents": _A,
    "api.routes.recover_all_ready": _A,
    "api.routes.run_recovery": _A,
    "api.routes.export_transfer_trace": _A,
    "api.routes.save_transfer_trace": _A,                    # the same file, saved where chosen (desktop)
    "api.routes.performance_diagnostics": _A,
    "api.routes.pause_processing": _A,
    "api.routes.resume_processing": _A,
    "api.routes.trigger_backup": _A,
    "api.routes.list_backups": _A,
    "api.routes.add_backup": _A,
    "api.routes.save_backup": _A,
    "api.routes.save_backup_where_chosen": _A,               # the same file, saved where chosen (desktop)
    "api.routes.local_port": _A,                             # the desktop application's Local Port
    "api.routes.desktop_frame": _A,                          # the desktop window's frame in the page's theme
    "api.routes.desktop_quit": _A,                           # Quit, confirmed in the desktop window's own page
    "api.routes.desktop_window_session": _A,                 # the desktop window's own credential (AC-01)
    "api.routes.desktop_browser_pairings": _A,               # browsers asking to connect, in the window
    "api.routes.desktop_approve_browser": _A,                # ... approved there, with the window's credential
    "api.routes.desktop_deny_browser": _A,
    "api.routes.desktop_window_state": _A,                   # the desktop window's release answer and kept state
    "api.routes.desktop_window_parked": _A,                  # the parked desktop window page's wait for Open
    "api.routes.desktop_window_restore": _A,                 # the state a released desktop window comes back to
    "api.routes.desktop_window_blanked": _A,                 # the desktop window's page says its close blank is drawn
    "api.routes.desktop_take_drop": _SUB,                    # a file dropped on the desktop window, taken by its page
    "api.routes.choose_local_port": _A,
    "api.routes.remove_backup": _A,
    "api.routes.restore_backup": _A,
    "api.routes.drop_page_cache_ep": _A,
    "api.routes.memory_info_ep": _A,
    "api.routes.wipe_database_admin": _A,
    "api.routes.get_execution_runtime_limits": _A,
    "api.routes.patch_execution_runtime_limits": _A,
    "api.routes.get_execution_runtime_status": _A,
    "api.routes.get_transfer_policy_ep": _A,
    "api.routes.patch_transfer_policy": _A,
    "api.routes.get_integration_configuration": _A,
    "api.routes.patch_integration_configuration": _A,
    "api.routes.list_integration_groups": _A,
    "api.routes.patch_integration_group_configuration": _A,
    "api.routes.get_stats_report": _A,
    "api.routes.send_stats_report_ep": _A,
    "api.routes.trigger_stats_snapshot": _A,
    "api.routes.trigger_full_sync": _A,
    "api.routes.trigger_deep_sync": _A,
    "api.routes.sse_subscriber_count": _A,
    "api.routes.disk_guard_status": _A,
    "api.routes.cleanup_alldebrid_orphans_endpoint": _A,
    "api.routes.create_usenet_server": _A,
    "api.routes.update_usenet_server": _A,
    "api.routes.delete_usenet_server": _A,
}

# Served paths that are not routed actions.
_DOCUMENTATION_PATHS = frozenset({"/openapi.json"})


def action_name(endpoint) -> str:
    return f"{getattr(endpoint, '__module__', '')}.{getattr(endpoint, '__name__', '')}"


def non_route_capability(path: str) -> Capability:
    """The capability a request needs for a path no routed action serves."""
    return Capability.ADMINISTER if str(path or "") in _DOCUMENTATION_PATHS else Capability.INTERFACE


def denial(principal: Principal | None) -> HTTPException:
    if principal is None or not principal.role:
        return DisplayError(401, "Unauthorized", code="auth.unauthorized")
    return DisplayError(403, "Forbidden", code="auth.forbidden")


async def authorize_request(request: Request) -> None:
    """The application dependency: every routed request, against ``ACTIONS``."""
    capability = ACTIONS.get(action_name(request.scope.get("endpoint")))
    principal = getattr(request.state, "principal", None)
    if capability is None:
        raise DisplayError(403, "Forbidden", code="auth.forbidden")
    if not permits(principal, capability):
        raise denial(principal)


async def demand_owner(principal: Principal, account_id: str | None) -> bool:
    """Whether ``principal`` owns demand recorded for ``account_id``: the same
    account, or an account since merged into it. Unattributed and legacy
    demand belongs to nobody."""
    if not account_id or not principal.account_id:
        return False
    if account_id == principal.account_id:
        return True
    from auth.accounts import canonical_account_id

    return await canonical_account_id(account_id) == principal.account_id


async def destruction_precondition(principal: Principal, repository, transfer_id: int, *, files: bool = False):
    """Whether ``principal`` may destroy or redirect one transfer's work, and
    the outstanding demand it is authorized against.

    Requires ``TRANSFERS_DESTROY`` and, unless Admin, ownership of every
    outstanding demand that work serves -- its own and every transfer
    consolidated into its artifacts (nobody's demand outstanding means nobody
    is deprived). Returns ``(permitted, expected_demand)``: ``None`` for an
    Admin's unconditional act, otherwise the demand IDs the act must still
    find, and no more, when it commits.

    ``files``: the act also deletes the completed downloaded files. Those may be
    all that a finished, withdrawn request has left, so a non-Admin must then own
    every request ever recorded for them (``TransferRepository.file_claims_many``):
    withdrawn ones, and those of accounts since disabled, deleted or merged and of
    transfers whose work went into the files. A claim with no known account is
    nobody's, and no claim at all permits nothing. The IDs returned are then
    those claims, which hold every outstanding demand."""
    if not permits(principal, Capability.TRANSFERS_DESTROY):
        return False, None
    if principal.role == Role.ADMIN.value:
        return True, None
    rows = await repository.outstanding_demand(int(transfer_id))
    for row in rows:
        if not await demand_owner(principal, row.get("account_id")):
            return False, None
    if files:
        rows = (await repository.file_claims_many((transfer_id,)))[int(transfer_id)]
        if not rows:
            return False, None
        for account_id in {row["account_id"] for row in rows}:
            if not await demand_owner(principal, account_id):
                return False, None
    return True, frozenset(str(row["id"]) for row in rows)


async def destruction_permitted(principal: Principal, repository, transfer_id: int) -> bool:
    return (await destruction_precondition(principal, repository, transfer_id))[0]


async def transfer_access(principal: Principal | None, repository, transfer_ids) -> dict[int, dict]:
    """What the interface may offer this caller on each transfer, from the
    same policy and demand as ``destruction_precondition``:

    * ``destroy`` -- whether every destructive whole-transfer act (delete,
      cancel, block, candidate or route switch; one rule governs them all)
      is permitted to the caller now;
    * ``delete_files`` -- whether a delete may also delete the completed
      downloaded files (``destruction_precondition(files=True)``);
    * ``own_requests`` -- the caller's outstanding demand IDs the transfer's
      work serves (its own and transfers consolidated into it), each
      accepted by ``POST /api/requests/{id}/withdraw``.

    A presentation hint read now: every act is re-authorized, and re-checked
    against current demand, when it commits."""
    from auth.accounts import owned_account_ids

    ids = sorted({int(item) for item in transfer_ids})
    may_destroy = permits(principal, Capability.TRANSFERS_DESTROY)
    may_withdraw = permits(principal, Capability.DEMAND_OWN)
    if not ids or not (may_destroy or may_withdraw) or not principal.account_id:
        return {item: {"destroy": False, "delete_files": False, "own_requests": []} for item in ids}
    owned = set(await owned_account_ids(principal.account_id))
    admin = principal.role == Role.ADMIN.value
    access = {}
    for transfer_id, rows in (await repository.outstanding_demand_many(ids)).items():
        access[transfer_id] = {
            "destroy": may_destroy and (admin or all(row.get("account_id") in owned for row in rows)),
            "own_requests": sorted(str(row["id"]) for row in rows
                                   if may_withdraw and row.get("account_id") in owned),
        }
        access[transfer_id]["delete_files"] = access[transfer_id]["destroy"]
    if not admin:
        asked = [item for item, entry in access.items() if entry["destroy"]]
        for transfer_id, claims in (await repository.file_claims_many(asked)).items():
            access[transfer_id]["delete_files"] = bool(claims) and all(row["account_id"] in owned for row in claims)
    return access


async def require_destruction(request: Request, repository, transfer_id: int, *, files: bool = False):
    """The demand a destructive route is authorized against, or ``403``."""
    principal = getattr(request.state, "principal", None)
    permitted, expected = (await destruction_precondition(principal, repository, transfer_id, files=files)
                           if principal is not None else (False, None))
    if not permitted:
        if files and principal is not None and await destruction_permitted(principal, repository, transfer_id):
            raise DisplayError(403, "The downloaded files cannot be deleted because another account may also have "
                                    "requested them. Nothing was removed.", code="transfer.files_requested_by_other")
        raise DisplayError(403, "Another account still needs this transfer; withdraw your own request instead", code="transfer.needed_by_other",)
    return expected
