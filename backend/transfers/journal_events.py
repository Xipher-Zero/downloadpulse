"""The transfer core's event-journal vocabulary.

Each function builds the ONE journal event for one canonical occurrence; the
owner that commits the occurrence records it (``db.event_journal.record``)
inside that same transaction. Nothing here reads state or decides anything:
every fact comes from the owner that established it. Messages are short and
neutral; integration ids are context, never part of the type.
"""
from __future__ import annotations

from db.event_journal import JournalEvent
from transfers.models import TransferState

_STATE_LABELS = {
    TransferState.ACCEPTED: ("accepted", "Transfer accepted"),
    TransferState.RESOLVING: ("resolving", "Transfer resolving"),
    TransferState.INPUT_REQUIRED: ("input_required", "Transfer waiting for input"),
    TransferState.READY: ("ready", "Transfer ready"),
    TransferState.QUEUED: ("queued", "Transfer queued"),
    TransferState.TRANSFERRING: ("transferring", "Transfer downloading"),
    TransferState.PAUSED: ("paused", "Transfer paused"),
    TransferState.VERIFYING: ("verifying", "Transfer verifying"),
    TransferState.POST_PROCESSING: ("post_processing", "Transfer post-processing"),
    TransferState.COMPLETED: ("completed", "Transfer completed"),
    TransferState.CONSOLIDATED: ("consolidated", "Transfer consolidated"),
    TransferState.FAILED: ("failed", "Transfer failed"),
    TransferState.CANCELLED: ("cancelled", "Transfer cancelled"),
    TransferState.DELETED: ("deleted", "Transfer deleted"),
}
_STATE_OUTCOMES = {
    TransferState.COMPLETED: "succeeded", TransferState.FAILED: "failed", TransferState.CANCELLED: "cancelled",
}
# Leaving Paused for one of these is a resume: the outcome says so, as a fact
# of the transition, for whoever reads the journal (the desktop's notices).
_RESUMED_INTO = frozenset({TransferState.ACCEPTED, TransferState.RESOLVING, TransferState.INPUT_REQUIRED,
                           TransferState.READY, TransferState.QUEUED, TransferState.TRANSFERRING,
                           TransferState.VERIFYING, TransferState.POST_PROCESSING})


def _with_error(message: str, error) -> str:
    return f"{message}: {error.message}" if error is not None else message


def _transfer(transfer_id: int, event_type: str, severity: str, message: str, **fields) -> JournalEvent:
    return JournalEvent("transfer", event_type, severity, message, "transfer", subject_id=transfer_id,
                        transfer_id=transfer_id, provenance=f"torrents:{transfer_id}", **fields)


# ── transfer lifecycle ──────────────────────────────────────────────────────

def accepted(transfer_id: int) -> JournalEvent:
    return _transfer(transfer_id, "transfer.accepted", "info", "Transfer accepted",
                     occurrence_key=f"transfer:{transfer_id}:accepted")


def renamed(transfer_id: int) -> JournalEvent:
    """The transfer's name, as the lists show it, changed to its provider's
    authoritative name (a media link's title, once known; operator, 2026-12-12,
    T-3). Its recorded ``subject_name`` is the new name, so the Activity Log
    shows the one link it was submitted as beneath it (``_name_provenance``).
    The changed stored name is the once-only guard: no occurrence key."""
    return _transfer(transfer_id, "transfer.renamed", "info", "Transfer renamed")


def lifecycle(transfer_id: int, previous: str, target, error=None) -> JournalEvent:
    """A committed transfer state (or failure classification) change."""
    target = TransferState(target)
    label, message = _STATE_LABELS[target]
    severity = "error" if target == TransferState.FAILED else "warning" if error is not None else "info"
    try:
        before = _STATE_LABELS[TransferState(previous)][0].replace("_", " ")
    except ValueError:
        before = None
    resumed = previous == TransferState.PAUSED and target in _RESUMED_INTO
    return _transfer(transfer_id, f"transfer.{label}", severity, _with_error(message, error),
                     outcome=_STATE_OUTCOMES.get(target) or ("resumed" if resumed else None), error=error,
                     detail=f"Previously {before}" if before and previous != target else None)


def deleted(transfer_id: int, *, remote: bool) -> JournalEvent:
    return _transfer(transfer_id, "transfer.deleted", "info", "Transfer deleted",
                     detail="Provider resources are removed too" if remote else None)


def payload_deletion(transfer_id: int, counts: dict) -> JournalEvent:
    """How the deletion of a deleted transfer's downloaded files, asked for with
    that Delete, ended, file by file -- once, when none is still pending."""
    kept, failed, gone = counts["kept"], counts["failed"], counts["missing"]
    parts = [f"{count} {words}" for count, words in (
        (counts["deleted"], "deleted"), (kept, "kept: not confirmed safe to delete"),
        (failed, "could not be deleted"), (gone, "no longer there")) if count]
    if failed or kept:
        return _transfer(transfer_id, "transfer.files_kept", "error" if failed else "warning",
                         "Downloaded files not all deleted", detail="; ".join(parts))
    if not counts["deleted"]:
        return _transfer(transfer_id, "transfer.files_missing", "info", "Downloaded files were no longer there",
                         detail="; ".join(parts))
    return _transfer(transfer_id, "transfer.files_deleted", "info", "Downloaded files deleted",
                     detail="; ".join(parts))


def retired(transfer_id: int) -> JournalEvent:
    """A cancelled transfer left the ordinary lists because the automation that
    asked for it withdrew its last request (``retire_unclaimed``): its
    cancellation is already recorded, and this is neither a deletion by anyone
    nor a second cancellation (1.0.16)."""
    return _transfer(transfer_id, "transfer.retired", "info", "Transfer retired",
                     detail="Removed from the lists: no request still needs it")


def handed_off(transfer_id: int, *, transfers: int) -> JournalEvent:
    """A collection's confirmed members were each handed to a transfer of
    their own (Individual transfers): this transfer acquires nothing itself
    and leaves the lists. Never a deletion by anyone and never a completion."""
    return _transfer(transfer_id, "transfer.handed_off", "info", "Transfer handed off",
                     detail=f"Each selected item is its own transfer ({transfers})",
                     occurrence_key=f"transfer:{transfer_id}:handed_off")


def handed_off_from(transfer_id: int, *, source_transfer_id: int) -> JournalEvent:
    """This transfer is one confirmed member of a collection submitted with
    Individual transfers, handed off from ``source_transfer_id``."""
    return _transfer(transfer_id, "transfer.handed_off_from", "info", "Transfer accepted from a collection",
                     related_transfer_id=source_transfer_id,
                     detail=f"Handed off from transfer {source_transfer_id}",
                     occurrence_key=f"transfer:{transfer_id}:handed_off_from")


def queue_moved(transfer_id: int, *, before_id: int | None, after_id: int | None, promoted: bool) -> JournalEvent:
    """An operator moved the transfer in the queue: where it now sits, by
    its neighbours, and whether the move promoted it, so lower-ranked
    downloads may yield their slots to it."""
    where = (f"before transfer {before_id}" if before_id is not None
             else f"after transfer {after_id}" if after_id is not None else "to the top")
    detail = f"Moved {where}"
    if promoted:
        detail += "; lower-ranked downloads yield their slots while a transfer that overtook waits for one"
    return _transfer(transfer_id, "transfer.queue_moved", "info", "Transfer moved in the queue", detail=detail)


def queue_reaffirmed(transfer_id: int, *, confirmed: int) -> JournalEvent:
    """An operator reaffirmed the transfer's place in the queue, confirming
    the restarts of lower-ranked downloads that its slot still needs."""
    return _transfer(transfer_id, "transfer.queue_reaffirmed", "info", "Queue position reaffirmed",
                     detail=f"Confirmed restarting {confirmed} lower-ranked "
                            f"{'download' if confirmed == 1 else 'downloads'} so this transfer can start")


# ── routing ─────────────────────────────────────────────────────────────────

_ROUTE_ENDS = {
    "resolved": ("routing.route_resolved", "info", "Route resolved", None),
    "identified": ("routing.route_identified", "info", "Source identified on this route", "identified"),
    "failed": ("routing.route_failed", "warning", "Route failed", "failed"),
    "declined": ("routing.route_declined", "info", "Provider declined the route", "declined"),
    "exhausted": ("routing.route_exhausted", "warning", "Route exhausted on this provider", "exhausted"),
}


def _route(event_type, severity, message, *, transfer_id, request_id, attempt_id, provider_id, **fields):
    return JournalEvent("routing", event_type, severity, message, "route_attempt", subject_id=attempt_id,
                        transfer_id=transfer_id, integration_id=provider_id,
                        provenance=f"route_attempt_provenance:{attempt_id}", **fields)


def route_started(*, transfer_id, request_id, attempt_id, provider_id, operation, transition_kind,
                  transition_reason, previous_provider_id) -> JournalEvent:
    if operation == "refresh":
        event_type, message = "routing.candidate_refresh_started", "Candidate refresh started"
    elif transition_kind == "provider_change":
        event_type, message = "routing.provider_changed", "Route moved to another provider"
    elif transition_kind == "resolution_retry":
        event_type, message = "routing.route_retried", "Route retried"
    else:
        event_type, message = "routing.route_started", "Route started"
    detail = f"Provider {provider_id}"
    if previous_provider_id:
        detail += f"; previously {previous_provider_id}"
    if transition_reason:
        detail += f" ({str(transition_reason).replace('_', ' ')})"
    return _route(event_type, "info", message, transfer_id=transfer_id, request_id=request_id,
                  attempt_id=attempt_id, provider_id=provider_id, detail=detail,
                  occurrence_key=f"route:{attempt_id}:started")


def route_ended(outcome: str, *, transfer_id, request_id, attempt_id, provider_id, error=None) -> JournalEvent:
    event_type, severity, message, result = _ROUTE_ENDS[outcome]
    return _route(event_type, severity, _with_error(message, error), transfer_id=transfer_id,
                  request_id=request_id, attempt_id=attempt_id, provider_id=provider_id, outcome=result,
                  error=error, occurrence_key=f"route:{attempt_id}:{outcome}")


def root_route_switched(*, transfer_id, request_id, attempt_id, provider_id, previous_provider_id,
                        artifact_ids) -> JournalEvent:
    """An operator's provider switch of ONE root of a transfer committed: the
    root, both providers and the files whose selected source that root alone
    produced (the only writers it affected)."""
    files = ", ".join(f"#{artifact_id}" for artifact_id in artifact_ids) or "none yet"
    return _route("routing.root_switched", "info", "Provider switched for one source of this transfer",
                  transfer_id=transfer_id, request_id=request_id, attempt_id=attempt_id, provider_id=provider_id,
                  detail=f"Provider {provider_id}; previously {previous_provider_id}; source {request_id}; "
                         f"files {files}",
                  occurrence_key=f"route:{attempt_id}:root_switched")


def root_candidates_replaced(*, transfer_id, request_id, attempt_id, provider_id, artifact_ids,
                             reselected_ids) -> JournalEvent:
    """A switched root resolved on its new provider and its candidates took
    the place of the replaced route's on every file it supplies; the files
    whose selected source was that root's now select the new one."""
    files = ", ".join(f"#{artifact_id}" for artifact_id in artifact_ids) or "none"
    selected = ", ".join(f"#{artifact_id}" for artifact_id in reselected_ids) or "none"
    return _route("routing.root_candidates_replaced", "info", "New provider's source took the replaced one's place",
                  transfer_id=transfer_id, request_id=request_id, attempt_id=attempt_id, provider_id=provider_id,
                  detail=f"Provider {provider_id}; source {request_id}; files {files}; now selected on {selected}",
                  occurrence_key=f"route:{attempt_id}:candidates_replaced")


def request_failed(*, transfer_id, request_id, error, retrying: bool, source: str | None = None) -> JournalEvent:
    """A source request's failure as its failure owner decided it: retried
    later (warning) or terminal for that request (error). Never the
    transfer's own outcome, which its lifecycle records. ``source`` names
    which of the transfer's inputs failed (its safe position and host)."""
    return JournalEvent(
        "routing", "routing.request_failed", "warning" if retrying else "error",
        _with_error("Source request failed" + (f" ({source})" if source else "")
                    + (", retry scheduled" if retrying else ""), error),
        "request", subject_id=request_id, transfer_id=transfer_id, outcome="retrying" if retrying else "failed",
        error=error, provenance=f"transfer_requests:{request_id}")


# ── provider resources ──────────────────────────────────────────────────────

_RESOURCE_STATES = {
    "preparing": ("info", "Provider resource preparing"),
    "available": ("info", "Provider resource available"),
    "unavailable": ("warning", "Provider resource unavailable"),
    "absent": ("info", "Provider resource no longer exists"),
    "expired": ("warning", "Provider resource expired"),
    "unknown": ("warning", "Provider resource state unknown"),
}


def _resource(event_type, severity, message, *, transfer_id, binding_id, provider_id, **fields):
    return JournalEvent("resource", event_type, severity, message, "provider_resource", subject_id=binding_id,
                        transfer_id=transfer_id, integration_id=provider_id,
                        provenance=f"provider_resources:{binding_id}", **fields)


def resource_state(*, transfer_id, binding_id, provider_id, previous, state) -> JournalEvent:
    state = str(state)
    severity, message = _RESOURCE_STATES.get(state, ("info", "Provider resource changed"))
    if previous is None:
        return _resource("resource.bound", "info", "Provider resource bound", transfer_id=transfer_id,
                         binding_id=binding_id, provider_id=provider_id, detail=f"Initial state {state}")
    return _resource(f"resource.{state}" if state in _RESOURCE_STATES else "resource.changed", severity, message,
                     transfer_id=transfer_id, binding_id=binding_id, provider_id=provider_id,
                     detail=f"Previously {previous}")


def resource_cleanup_completed(*, transfer_id, binding_id, provider_id, token, absent) -> JournalEvent:
    return _resource("resource.cleanup_completed", "info",
                     "Provider resource removed" if absent else "Provider resource cleanup finished",
                     transfer_id=transfer_id, binding_id=binding_id, provider_id=provider_id, outcome="succeeded",
                     occurrence_key=f"resource:{binding_id}:cleanup:{token}")


def resource_cleanup_abandoned(*, transfer_id, binding_id, provider_id, error, token) -> JournalEvent:
    return _resource("resource.cleanup_abandoned", "error",
                     _with_error("Provider resource cleanup abandoned", error), transfer_id=transfer_id,
                     binding_id=binding_id, provider_id=provider_id, outcome="abandoned", error=error,
                     occurrence_key=f"resource:{binding_id}:cleanup:{token}")


def standby(event: str, *, transfer_id, standby_id, provider_id, error=None) -> JournalEvent:
    severity, message = {
        "bound": ("info", "Standby provider resource prepared"),
        "failed": ("warning", "Standby provider resource could not be prepared"),
        "promoted": ("info", "Standby provider resource promoted"),
        "retained": ("info", "Previous provider resource kept as standby"),
    }[event]
    return JournalEvent("resource", f"resource.standby_{event}", severity, _with_error(message, error),
                        "standby_resource", subject_id=standby_id, transfer_id=transfer_id,
                        integration_id=provider_id, error=error, provenance=f"standby_resources:{standby_id}",
                        occurrence_key=f"standby:{standby_id}:{event}" if event == "promoted" else None)


# ── file selection ──────────────────────────────────────────────────────────

def selection(event: str, *, transfer_id, selection_id, provider_id=None, detail=None) -> JournalEvent:
    severity, message = {
        "offered": ("info", "File selection available"),
        "confirmed": ("info", "File selection confirmed"),
        "dismissed": ("info", "File selection closed; all files selected"),
        "decided": ("info", "File selection decided automatically"),
        "held": ("warning", "File selection held: continuity could not be proven"),
    }[event]
    return JournalEvent("selection", f"selection.{event}", severity, message, "file_selection",
                        subject_id=selection_id, transfer_id=transfer_id, integration_id=provider_id, detail=detail,
                        provenance=f"transfer_file_selections:{selection_id}")


# ── consolidation ───────────────────────────────────────────────────────────

def consolidation(event: str, *, transfer_id, related_transfer_id=None, detail=None,
                  occurrence_key=None) -> JournalEvent:
    message = {
        "consolidated": "Transfer consolidated into canonical artifacts",
        "reopened": "Consolidated transfer reopened",
        "ownership_converged": "Collection member ownership converged",
        "source_merged": "Equivalent source merged as an alternate for a file",
        "resumed_for_claim": "Resumed: the same file was requested again",
        "resumed_for_other_account": "Resumed: another account requested the same file",
    }[event]
    return JournalEvent("consolidation", f"consolidation.{event}", "info", message, "transfer",
                        subject_id=transfer_id, transfer_id=transfer_id, related_transfer_id=related_transfer_id,
                        detail=detail, provenance=f"torrents:{transfer_id}", occurrence_key=occurrence_key)


# ── execution ───────────────────────────────────────────────────────────────

def _artifact(event_type, severity, message, *, transfer_id, artifact_id, **fields):
    return JournalEvent("execution", event_type, severity, message, "artifact", subject_id=artifact_id,
                        transfer_id=transfer_id, provenance=f"download_files:{artifact_id}", **fields)


def directory_retired(*, transfer_id, artifact_id) -> JournalEvent:
    """A completed collection's folder, found empty once every claim on it was
    a settled delivery, removed. Truthful about what happened: the folder was
    already empty; nothing inside it was deleted by DownloadPulse."""
    return _artifact("execution.folder_retired", "info",
                     "Empty download folder removed after its delivery was acknowledged; it held nothing",
                     transfer_id=transfer_id, artifact_id=artifact_id)


def execution_started(*, transfer_id, artifact_id, attempt_id, executor_id, provider_id) -> JournalEvent:
    return JournalEvent("execution", "execution.started", "info", "Download started", "execution_attempt",
                        subject_id=attempt_id, transfer_id=transfer_id, integration_id=executor_id,
                        detail=f"Artifact {artifact_id}" + (f"; source provider {provider_id}" if provider_id else ""),
                        provenance=f"execution_attempts:{attempt_id}",
                        occurrence_key=f"execution:{attempt_id}:started")


def execution_ended(state: str, *, transfer_id, artifact_id, attempt_id, executor_id, error=None) -> JournalEvent:
    event_type, severity, message, outcome = {
        "failed": ("execution.attempt_failed", "warning", "Download attempt failed", "failed"),
        "absent": ("execution.attempt_lost", "warning", "Download attempt no longer exists", "failed"),
        "cancelled": ("execution.attempt_cancelled", "info", "Download attempt stopped", "cancelled"),
    }[state]
    return JournalEvent("execution", event_type, severity, _with_error(message, error), "execution_attempt",
                        subject_id=attempt_id, transfer_id=transfer_id, integration_id=executor_id,
                        outcome=outcome, error=error, detail=None if error is not None else f"Artifact {artifact_id}",
                        provenance=f"execution_attempts:{attempt_id}",
                        occurrence_key=f"execution:{attempt_id}:{state}")


def artifact_completed(*, transfer_id, artifact_id, filename) -> JournalEvent:
    return _artifact("execution.file_completed", "info", "File completed", transfer_id=transfer_id,
                     artifact_id=artifact_id, outcome="succeeded", detail=filename)


def artifact_failed(*, transfer_id, artifact_id, filename, error) -> JournalEvent:
    return _artifact("execution.file_failed", "error", _with_error("File failed", error), transfer_id=transfer_id,
                     artifact_id=artifact_id, outcome="failed", error=error, detail=filename)


_SWITCH_STAGES = {
    "switched": ("execution.source_switched", None),
    "pending": ("execution.source_switch_pending", "Download source selected; it takes effect when the download resumes"),
    "withdrawn": ("execution.source_switch_withdrawn", "Pending download source change withdrawn"),
}


def source_switch(provenance: dict, stage: str, *, old_source: str | None, new_source: str | None,
                  activation_record_id: int) -> JournalEvent:
    """A committed change of an artifact's download source, from the one
    candidate-activation record its commit writes. ``authority`` says who
    initiated it; ``partial_decision`` what happened to the partial data.
    Identity is that record (``activation_record_id``): one per committed
    activation, so switching back and forth between the same candidates is
    as many occurrences as commits, and none for a refused switch."""
    event_type, message = _SWITCH_STAGES[stage]
    authority = provenance.get("authority")
    operator = authority in {"user_candidate_switch", "user_route_switch"}
    if message is None:
        message = ("Download source switched to the provider the operator chose" if authority == "user_route_switch"
                   else "Download source switched by the operator" if operator
                   else "Download source switched automatically")
    detail = f"{old_source or 'unknown source'} -> {new_source or 'unknown source'}"
    if provenance.get("partial_decision"):
        detail += f"; partial download {str(provenance['partial_decision']).replace('_', ' ')}"
    artifact_id = int(provenance["artifact_id"])
    return JournalEvent(
        "execution", event_type, "info", message, "artifact", subject_id=artifact_id,
        transfer_id=int(provenance["transfer_id"]), integration_id=provenance.get("new_provider_id") or None,
        detail=detail, provenance=f"application_events:{int(activation_record_id)}",
        occurrence_key=f"activation:{int(activation_record_id)}")


def size_refined(*, transfer_id, artifact_id, previous, total) -> JournalEvent:
    return _artifact("execution.size_refined", "warning",
                     "Final verified materialization refined execution-observed artifact size",
                     transfer_id=transfer_id, artifact_id=artifact_id, detail=f"{previous} -> {total} bytes")


# ── recovery and continuation ───────────────────────────────────────────────

_RECOVERY_ACTIONS = {
    "reconcile": ("info", "Recovery: reconciling"),
    "retry_same_candidate": ("info", "Recovery: retrying the same source"),
    "backoff": ("info", "Recovery: backing off before retrying"),
    "refresh_candidate": ("info", "Recovery: refreshing the source"),
    "try_alternate_candidate": ("info", "Recovery: switching to another source"),
    "wait_for_resource": ("info", "Recovery: waiting for the provider resource"),
    "wait_for_provider": ("info", "Recovery: waiting for the provider"),
    "wait_for_operator": ("warning", "Recovery: operator action required"),
    "fail_permanently": ("error", "Recovery: giving up"),
}


def recovery_decided(*, transfer_id, artifact_id, decision_id, action, reason, error=None) -> JournalEvent:
    severity, message = _RECOVERY_ACTIONS.get(str(action), ("info", "Recovery decision"))
    return JournalEvent("recovery", "recovery.decided", severity, message, "artifact", subject_id=artifact_id,
                        transfer_id=transfer_id, outcome=str(action), error=error,
                        detail=str(reason).replace("_", " ") if reason else None,
                        provenance=f"artifact_recovery_state:{artifact_id}",
                        occurrence_key=f"recovery:{decision_id}")


def recovery_quiesced(*, transfer_id, artifact_id, reason) -> JournalEvent:
    exhausted = reason == "recovery_exhausted"
    return JournalEvent("recovery", "recovery.exhausted" if exhausted else "recovery.waiting",
                        "error" if exhausted else "warning",
                        "Recovery exhausted" if exhausted else "Recovery waiting",
                        "artifact", subject_id=artifact_id, transfer_id=transfer_id,
                        detail=str(reason).replace("_", " ") if reason else None,
                        provenance=f"artifact_recovery_state:{artifact_id}")


_CONTINUATION = {
    "writer_parked": ("info", "Partial download parked for continuation"),
    "writer_retired": ("info", "Previous download writer retired"),
    "native_retarget": ("warning", "Download could not be moved in place; continuing another way"),
}


def continuation(event: str, *, transfer_id, artifact_id, detail=None) -> JournalEvent:
    severity, message = _CONTINUATION[event]
    return JournalEvent("recovery", f"recovery.{event}", severity, message, "artifact", subject_id=artifact_id,
                        transfer_id=transfer_id, detail=detail, provenance=f"artifact_material_state:{artifact_id}")


def material_invalidated(*, transfer_id, artifact_id, reason) -> JournalEvent:
    return JournalEvent("storage", "storage.material_discarded", "warning", "Partial download data discarded",
                        "artifact", subject_id=artifact_id, transfer_id=transfer_id,
                        detail=str(reason).replace("_", " ") if reason else None,
                        provenance=f"artifact_material_state:{artifact_id}")


# ── input and post-processing ───────────────────────────────────────────────

def input_requested(*, transfer_id, challenge_id, generation, integration_id, message) -> JournalEvent:
    return JournalEvent("input", "input.requested", "warning", message, "input_challenge",
                        subject_id=challenge_id, transfer_id=transfer_id, integration_id=integration_id,
                        provenance=f"transfer_input_challenges:{challenge_id}",
                        occurrence_key=f"input:{challenge_id}:{generation}:requested")


def input_accepted(*, transfer_id, challenge_id, generation, integration_id) -> JournalEvent:
    return JournalEvent("input", "input.accepted", "info", "Requested input accepted", "input_challenge",
                        subject_id=challenge_id, transfer_id=transfer_id, integration_id=integration_id,
                        provenance=f"transfer_input_challenges:{challenge_id}",
                        occurrence_key=f"input:{challenge_id}:{generation}:accepted")


def extraction(event: str, *, transfer_id, processor_id, outcome=None) -> JournalEvent:
    if event == "started":
        return JournalEvent("extraction", "extraction.started", "info", "Post-processing started", "postprocess",
                            subject_id=processor_id, transfer_id=transfer_id, integration_id=processor_id,
                            provenance=f"postprocess_attempts:{transfer_id}:{processor_id}")
    error = getattr(outcome, "error", None)
    kind = str(getattr(outcome, "kind", ""))
    if error is not None:
        event_type, severity, message, result = "extraction.failed", "error", _with_error("Post-processing failed", error), "failed"
    elif kind == "skipped":
        event_type, severity, message, result = "extraction.skipped", "info", "Post-processing skipped", "skipped"
    else:
        event_type, severity, message, result = "extraction.completed", "info", "Post-processing completed", "succeeded"
    return JournalEvent("extraction", event_type, severity, message, "postprocess", subject_id=processor_id,
                        transfer_id=transfer_id, integration_id=processor_id, outcome=result, error=error,
                        detail=getattr(outcome, "detail", None) or None,
                        provenance=f"postprocess_attempts:{transfer_id}:{processor_id}")
