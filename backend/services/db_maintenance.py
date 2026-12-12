"""
Database maintenance: the explicit whole-database wipe.

The event journal has no retention pruning: only this explicit, operator-
confirmed reset clears it (``db.event_journal.clear``), together with its
derived search index, and the reset itself is the first event of the cleared
journal -- written in the same transaction, into the same database file, so it
exists exactly when the reset committed.

Backups of any kind -- the pre-wipe safety backup included -- belong to the one
restore-point owner, ``services.backup``.
"""
from __future__ import annotations

import logging

from db import event_journal, resource_search
from db.database import get_db
from core.localization import CodedRuntimeError

logger = logging.getLogger("downloadpulse.db_maintenance")

TABLES = [
    "torrents",
    "download_files",
    "events",
    "event_journal",
    "event_journal_index",
    # The journal's derived FTS5 search index (present when the runtime
    # supports it), cleared with the journal by ``event_journal.clear``.
    "event_journal_fts",
    "event_journal_fts_data",
    "event_journal_fts_idx",
    "event_journal_fts_docsize",
    "event_journal_fts_config",
    # The derived original-resource search index (``db.resource_search``,
    # present when the runtime supports FTS5 trigram): its watermark is kept
    # and returned to zero, its rows cleared with the requests.
    "transfer_resource_index",
    "transfer_resource_fts",
    "transfer_resource_fts_data",
    "transfer_resource_fts_idx",
    "transfer_resource_fts_content",
    "transfer_resource_fts_docsize",
    "transfer_resource_fts_config",
    "stats_snapshots",
    "transfer_pause_intents",
    "deferred_provider_submissions",
    "transfer_controls",
    "transfer_requests",
    "transfer_demands",
    # External clients' jobs, delivery generations and advisory controls
    # (``external.store``): transfer history, like the demand they name.
    "external_controls",
    "external_deliveries",
    "external_jobs",
    "provider_resources",
    "standby_resources",
    "transfer_file_manifests",
    "transfer_file_manifest_entries",
    "transfer_file_selections",
    "transfer_file_selection_entries",
    "transfer_file_selection_intents",
    "pending_provider_choices",
    "transfer_file_selection_intent_entries",
    "resolution_attempts",
    "route_attempt_provenance",
    "execution_attempts",
    "execution_attempt_provenance",
    "canonical_candidate_bindings",
    "canonical_candidate_origins",
    "artifact_consolidations",
    "transfer_outcomes",
    "postprocess_attempts",
    "application_events",
    "artifact_recovery_state",
    "artifact_material_state",
    # Temporary provider quota holds are recovery state of pending work
    # (``transfers.repository``): a wipe forgets them with it; the next
    # refusal states the quota again.
    "provider_quota_holds",
    "integration_runtime_state",
    "transfer_input_challenges",
    "schema_migrations",
    # Accounts are identity configuration, not transfer state or history: the
    # wipe keeps every account, credential and OIDC binding, each User's own
    # notification configuration, each account's own appearance and the
    # installation's login appearance (``auth.accounts``).
    "accounts",
    "account_local_credentials",
    "account_oidc_bindings",
    "account_tokens",
    "account_notifications",
    "account_appearance",
    "login_appearance",
    # The installation's setup and each Admin's own setup rerun
    # (``services.setup_lifecycle``) are configuration too: a wipe never
    # makes an installation new again.
    "installation_setup",
    "account_setup_rerun",
]
_KEPT = frozenset({"transfer_controls", "schema_migrations", "event_journal_index", "transfer_resource_index",
                   "accounts", "account_local_credentials", "account_oidc_bindings", "account_tokens",
                   "account_notifications", "account_appearance", "login_appearance",
                   "installation_setup", "account_setup_rerun"})


async def wipe_database(*, verified_quiesced: bool = False) -> dict:
    if not verified_quiesced:
        raise CodedRuntimeError("Database wipe requires verified quiesced transfer state", code="maintenance.wipe_not_quiesced")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        # Operational integration state is application database state, not user
        # configuration. An explicit whole-database wipe deliberately purges it;
        # ordinary integration disablement never reaches this path.
        await db.execute("DELETE FROM integration_runtime_state")
        await db.execute("DELETE FROM transfer_input_challenges")
        # Provider quota holds are recovery state of the work being wiped.
        await db.execute("DELETE FROM provider_quota_holds")
        # File-selection intent and provenance are deleted child-first so no
        # orphan can outlive an explicit whole-database wipe: an intent's
        # entries, then the intent (which names its originating generation),
        # then the generations' own records.
        await db.execute("DELETE FROM pending_provider_choices")
        await db.execute("DELETE FROM transfer_file_selection_intent_entries")
        await db.execute("DELETE FROM transfer_file_selection_intents")
        await db.execute("DELETE FROM transfer_file_selection_entries")
        await db.execute("DELETE FROM transfer_file_selections")
        await db.execute("DELETE FROM transfer_file_manifest_entries")
        await db.execute("DELETE FROM transfer_file_manifests")
        # Canonical candidate/consolidation state, deleted child-first. Derived
        # from the real foreign keys, not assumed: an origin row references its
        # binding, plus download_files/torrents/transfer_requests/resolution_
        # attempts; a consolidation row references download_files/torrents/
        # transfer_requests; a binding row references download_files. All three
        # must therefore precede the resolution_attempts sweep below and the
        # request/artifact/transfer deletes that follow it. Foreign keys stay
        # enforced for the whole wipe; nothing here relies on ON DELETE CASCADE.
        await db.execute("DELETE FROM canonical_candidate_origins")
        await db.execute("DELETE FROM artifact_consolidations")
        await db.execute("DELETE FROM canonical_candidate_bindings")
        for table in (
            "application_events", "artifact_recovery_state", "artifact_material_state", "postprocess_attempts",
            "transfer_outcomes",
            "execution_attempt_provenance", "route_attempt_provenance",
            "execution_attempts", "resolution_attempts",
            # A standby preparation references its root request and its
            # provider_resources binding: it goes first.
            "standby_resources", "provider_resources",
            # External jobs name their demand (and a job's delivery
            # generations and controls name the job): child-first, before
            # the demand ledger they reference.
            "external_controls", "external_deliveries", "external_jobs",
            # Submitter demand references its transfer and root request.
            "transfer_demands",
        ):
            await db.execute(f"DELETE FROM {table}")
        await db.execute("DELETE FROM transfer_requests WHERE parent_id IS NOT NULL")
        await db.execute("DELETE FROM transfer_requests")
        await resource_search.clear(db)
        await db.execute("DELETE FROM transfer_pause_intents")
        await db.execute("DELETE FROM deferred_provider_submissions")
        await db.execute("DELETE FROM download_files")
        await db.execute("DELETE FROM events")
        await event_journal.clear(db)
        await db.execute("DELETE FROM stats_snapshots")
        await db.execute("DELETE FROM torrents")
        try:
            await db.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('torrents','download_files','events','stats_snapshots')"
            )
        except Exception as exc:
            logger.debug("sqlite_sequence reset skipped: %s", exc)
        await event_journal.record(db, event_journal.JournalEvent(
            "administration", "administration.database_reset", "warning",
            "Database reset: transfers and event history were cleared", "installation",
            detail="A safety backup was created before the reset"))
        await db.commit()

    logger.warning("Database wipe completed")
    return {"ok": True, "wiped_tables": [table for table in TABLES if table not in _KEPT]}
