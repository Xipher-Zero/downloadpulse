"""Safe browser projection over canonical transfer and recovery truth.

This extension owns no lifecycle, recovery policy, or persistence state. It
projects safe source identity plus the current durable recovery/lifecycle state
already owned by the canonical repository. Historical execution progress is
used only as retained artifact truth; it never creates another progress store.
"""
from __future__ import annotations

import json
from enum import StrEnum

from core.presentation_safety import safe_public_host
from db.database import get_db
from transfers import codec
from transfers import material as mat
from transfers._repository_base import (
    active_execution_progress_sql, active_execution_projection, canonical_artifact_membership_sql,
    is_canonical_artifact_row,
)
from transfers.canonical import (
    CONSOLIDATION_ESTABLISHED, CONSOLIDATION_MATCH_PENDING, consolidation_presentation,
)
from transfers.cohorts import unverified_association_count
from transfers.display_name import SubmittedRoots, TransferDisplayName, transfer_display_name
from transfers.manual_failover import switch_eligible
from transfers.models import BITTORRENT_REQUEST_KINDS, TORRENT_FILE_REQUEST_KINDS, SizeKnowledge, TransferState
from transfers.repository import TransferRepository as _CanonicalTransferRepository


_OPERATOR_WAKES = frozenset({"operator_retry"})

# "Can this child make future progress without an operator action?" (DP 1.0.12
# recovery leveling, Section 8) is defined as an EXCLUSION over the small,
# closed family of states that inherently need an operator (or represent no
# further work at all) -- not a hand-maintained inclusion list of every state
# considered autonomous "so far". A new wait/processing presentation status
# introduced later is correctly autonomous by default without touching this
# set; only a new operator-gated or terminal status needs to be added here.
# ``requires_attention``/``input_required`` are exactly the states this
# codebase reserves for "needs an explicit operator action"; ``paused`` needs
# an operator resume; ``failed`` is a permanent (fail_permanently) outcome
# with no further automatic retry -- an operator must retry or switch
# candidate. See ``is_autonomous_presentation`` below, the single semantic
# authority _aggregate_presentation consults.
_OPERATOR_GATED_PRESENTATION = frozenset({"requires_attention", "input_required", "paused", "failed"})
_TERMINAL_PRESENTATION = frozenset({"completed", "cancelled", "deleted", "consolidated"})


def is_autonomous_presentation(child) -> bool:
    """Whether a child's presentation represents work still capable of
    progressing without an operator action.

    ``child`` is a presentation dict as produced by ``recovery_presentation``
    (or anything exposing the same ``presentation_status``/
    ``attention_required`` keys). ``attention_required`` is checked directly
    -- the same semantic property ``recovery_presentation`` already computes
    for "needs an explicit operator decision" -- rather than re-deriving it
    from a status-string comparison.
    """
    if isinstance(child, dict):
        if child.get("attention_required"):
            return False
        status = child.get("presentation_status")
    else:
        status = child
    status = str(status or "").strip().lower()
    return status not in _OPERATOR_GATED_PRESENTATION and status not in _TERMINAL_PRESENTATION


_CAPACITY_WAIT_PRESENTATION = ("waiting_for_slot", "Waiting for execution slot", "queued")
_WAIT_PRESENTATION = {
    "retry_backoff": ("waiting_for_retry", "Waiting for retry", "queued"),
    "provider_disabled": ("waiting_for_provider", "Waiting for provider", "pending"),
    "provider_unavailable": ("waiting_for_provider", "Waiting for provider", "pending"),
    # A provider quota hold on the file's only usable source, until it
    # requalifies (``TransferPolicy.quota_requalify_seconds``).
    "provider_quota": ("waiting_for_provider", "Waiting for provider", "pending"),
    # The bound provider is still preparing the file's replacement source
    # (a refresh preparation, ``CandidateRefreshContinuation``).
    "provider_preparing": ("waiting_for_provider", "Waiting for provider", "pending"),
    "storage_unavailable": ("waiting_for_storage", "Waiting for storage", "pending"),
    "executor_unavailable": ("waiting_for_executor", "Waiting for executor", "pending"),
}

# Canonical "the provider is preparing the current resource" presentation
# override. This is presentation-only: the durable transfer lifecycle state is
# never changed. It reuses the existing ``waiting_for_provider`` presentation
# status/label already produced for provider-quiescence recovery, so no new
# frontend contract or badge is introduced.
_GENERIC_PENDING_PRESENTATION = frozenset({"pending", "processing"})
_WAITING_FOR_PROVIDER = ("waiting_for_provider", "Waiting for provider", "pending")


def waiting_for_provider_override(presentation_status, current_resource_state):
    """Return the canonical Waiting-for-provider presentation triple, or ``None``.

    Applies only when the transfer's CURRENT authoritative root provider-resource
    binding reports ``PREPARING`` (``current_resource_state``) and the transfer
    has not otherwise advanced past a generic pre-provider-work presentation
    (``presentation_status`` in ``pending``/``processing``). A historical,
    tombstoned, or predecessor resource can never reach this because the caller
    resolves ``current_resource_state`` from the current root binding only.
    """
    if str(current_resource_state or "").strip().lower() != "preparing":
        return None
    if str(presentation_status or "").strip().lower() not in _GENERIC_PENDING_PRESENTATION:
        return None
    state, label, badge = _WAITING_FOR_PROVIDER
    return {
        "presentation_status": state,
        "presentation_label": label,
        "presentation_badge_status": badge,
    }


_UNVERIFIED_CONSOLIDATION_LABEL = "Consolidated · Unverified"
_MATCH_PENDING_CONSOLIDATION_LABEL = "Consolidated · Match pending"
_INPUT_REQUIRED = ("input_required", "Input Required", "input_required")
_REQUIRES_ATTENTION = ("requires_attention", "Requires attention", "error")
_RECOVERING = ("recovering", "Recovering", "processing")

_RAW_PRESENTATION = {
    "completed": ("completed", "Done", "completed"),
    "paused": ("paused", "Paused", "paused"),
    "downloading": ("downloading", "Downloading", "downloading"),
    "queued": ("queued", "Queued", "queued"),
    "pending": ("pending", "Pending", "pending"),
    "processing": ("processing", "Processing", "processing"),
    "ready": ("ready", "Ready", "ready"),
    "verifying": ("verifying", "Verifying", "verifying"),
    "refresh_pending": ("recovering", "Recovering", "processing"),
    "unresolved": ("unresolved", "Resolving", "unresolved"),
    "cancelled": ("cancelled", "Cancelled", "cancelled"),
    "deleted": ("deleted", "Deleted", "deleted"),
    "consolidated": ("consolidated", "Consolidated", "consolidated"),
    "error": ("failed", "Failed", "error"),
    "failed": ("failed", "Failed", "error"),
    "lost": ("failed", "Failed", "error"),
    "unknown": ("unknown", "Awaiting confirmation", "unknown"),
}


def _candidate_source(value) -> dict[str, str] | None:
    if not isinstance(value, dict) or str(value.get("scope") or "").strip().lower() != "host":
        return None
    host = safe_public_host(value.get("key"))
    return {"kind": "host", "host": host} if host else None


_NOT_A_TORRENT_ROOT = object()


def public_source_identity(request_kind, candidate_source=None) -> dict[str, str]:
    """Project only a safe source identity, with root request-type precedence."""
    kind = str(request_kind or "").strip().lower()
    if kind == "magnet":
        return {"kind": "magnet"}
    if kind in TORRENT_FILE_REQUEST_KINDS:
        return {"kind": "torrent_file"}
    if kind in {"http", "https"}:
        return _candidate_source(candidate_source) or {"kind": "link"}
    return {"kind": "link"}


# The input a canonical candidate came from: the root request of the transfer
# that contributed it (canonical_candidate_origins), so a candidate a torrent
# brought into an HTTP transfer by consolidation reads as that torrent -- its
# own request is the provider's unlocked link, a child of that root. A
# transfer's own candidates are contributed by itself, so a magnet's provider
# descendants keep reading as the magnet. ``artifact`` and ``candidate`` are
# SQL expressions: parameters (``?``), or a correlated row's own columns.
def candidate_input_sql(artifact: str = "?", candidate: str = "?") -> str:
    return f"""SELECT r.payload
    FROM canonical_candidate_bindings b
    JOIN canonical_candidate_origins o ON o.binding_id = b.id
    JOIN transfer_requests r ON r.transfer_id = o.contributing_transfer_id AND r.parent_id IS NULL
    WHERE b.canonical_artifact_id = {artifact} AND b.candidate_id = {candidate}
    ORDER BY o.id, r.ordinal, r.id LIMIT 1"""


def candidate_inputs_sql(picked: str) -> str:
    """The same answer as ``candidate_input_sql`` for every row of the CTE
    ``picked`` (``transfer_id``, ``artifact_id``, ``candidate_id``) at once,
    set-oriented -- joined and ranked, never a correlated subquery per row:
    one row per transfer with ``payload`` and ``rank`` 1 for the input kept."""
    return f"""SELECT x.transfer_id, r.payload,
           ROW_NUMBER() OVER (PARTITION BY x.transfer_id ORDER BY o.id, r.ordinal, r.id) AS rank
    FROM {picked} x
    JOIN canonical_candidate_bindings b
      ON b.canonical_artifact_id = x.artifact_id AND b.candidate_id = x.candidate_id
    JOIN canonical_candidate_origins o ON o.binding_id = b.id
    JOIN transfer_requests r ON r.transfer_id = o.contributing_transfer_id AND r.parent_id IS NULL"""


def request_kind_of(payload) -> str:
    """A request payload's kind, lower-cased; '' when it cannot be read."""
    try:
        return str(codec.request(codec.load(payload) if isinstance(payload, str) else payload).kind or "").strip().lower()
    except (TypeError, ValueError, KeyError, AttributeError):
        return ""


async def _candidate_input_kind(db, transfer_id, *, completed: bool) -> str:
    """The input kind of the candidate this transfer is using: the delivered
    one once completed, else the bound candidate of the artifact being (or
    next to be) fetched; '' when there is none."""
    if completed:
        row = await db.fetchone(
            """SELECT p.artifact_id, p.candidate_id FROM execution_attempt_provenance p
                JOIN execution_attempts e ON e.id=p.execution_attempt_id
                WHERE p.transfer_id=? AND p.delivered=1 AND p.candidate_id IS NOT NULL
                ORDER BY e.updated_at DESC,p.ordinal DESC,e.id DESC LIMIT 1""",
            (transfer_id,),
        )
    else:
        row = await db.fetchone(
            """SELECT f.id AS artifact_id, b.candidate_id FROM download_files f
                JOIN canonical_candidate_bindings b
                  ON b.canonical_artifact_id=f.id AND b.candidate_order=f.selected_candidate+1
                WHERE f.torrent_id=? AND COALESCE(f.mirror_state,'')!='standby'
                  AND f.status NOT IN ('completed','cancelled','duplicate')
                ORDER BY CASE f.status WHEN 'downloading' THEN 0 WHEN 'paused' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,
                  f.updated_at DESC,f.id DESC LIMIT 1""",
            (transfer_id,),
        )
    if not row:
        return ""
    found = await db.fetchone(candidate_input_sql(), (row["artifact_id"], row["candidate_id"]))
    return request_kind_of(found["payload"]) if found else ""


def _decode_source(value):
    try:
        return codec.load(value, None)
    except (TypeError, ValueError, KeyError):
        return None


def recovery_presentation(status, context=None, *, paused=False, input_required=False,
                           capacity_only_blocked=False, awaiting_switched_provider=False):
    """Map persisted lifecycle/recovery truth to one thin presentation contract.

    ``capacity_only_blocked`` is a single fact supplied by the caller, sourced
    from ``transfers.convergence_engine.TransferEngine.capacity_only_blocked_ids``
    (DP 1.0.12 recovery leveling, Section 9) -- the set of artifact ids the
    REAL ``_dispatch()`` most recently reached the capacity admission gate for
    and rejected there, having already passed target validation, candidate
    expiry, existing-payload, ``executor.prepare()`` (no InputRequirement),
    and storage/pause admission via actual code execution. This function does
    NOT re-derive or re-check any of those gates itself -- it only reads the
    one boolean the execution-admission owner already decided, refining a
    genuinely plain ``queued`` row (no quiescence recorded) into the distinct
    ``waiting_for_slot`` presentation. Reset every reconcile cycle, so a
    caller that queries a stale/no-longer-true fact simply sees plain
    ``queued`` for at most one scheduler tick -- understating, never
    overstating, capacity as the cause.

    ``awaiting_switched_provider`` is the durable fact that the artifact is
    HELD for an operator switch's landing
    (``TransferRepository._replacement_held_artifacts``, the same predicate
    execution admission holds it by): its source's new provider has not
    delivered a candidate yet, so a plain ``queued`` row is waiting for that
    provider -- ``Waiting for provider`` -- never for an executor.
    """
    raw = str(status or "").strip().lower()
    context = context if isinstance(context, dict) else {}
    action = str(context.get("decision_action") or context.get("last_applied_action") or "").strip().lower()
    reason = str(context.get("decision_reason") or context.get("last_applied_reason") or "").strip()
    quiescence = str(context.get("quiescence_reason") or "").strip().lower()
    wake = str(context.get("wake_condition") or "").strip()

    if raw == "completed":
        state, label, badge = _RAW_PRESENTATION["completed"]
    elif paused or raw == "paused":
        state, label, badge = _RAW_PRESENTATION["paused"]
    elif input_required or quiescence == "input_required" or wake == "operator_input":
        state, label, badge = _INPUT_REQUIRED
    else:
        attention = bool(
            action == "wait_for_operator"
            and reason
            and wake in _OPERATOR_WAKES
        )
        if attention:
            state, label, badge = _REQUIRES_ATTENTION
        elif quiescence in _WAIT_PRESENTATION:
            state, label, badge = _WAIT_PRESENTATION[quiescence]
        elif raw in {"refresh_pending", "recovery_wait"} or context.get("recovery_claim_token"):
            state, label, badge = _RECOVERING
        elif action == "fail_permanently" and raw in {"error", "failed", "lost"}:
            state, label, badge = "failed", "Failed", "error"
        elif raw == "queued" and not quiescence and awaiting_switched_provider:
            state, label, badge = _WAITING_FOR_PROVIDER
        elif raw == "queued" and not quiescence and capacity_only_blocked:
            state, label, badge = _CAPACITY_WAIT_PRESENTATION
        else:
            state, label, badge = _RAW_PRESENTATION.get(raw, (raw or "unknown", (raw or "Unknown").replace("_", " ").title(), raw or "unknown"))

    return {
        "presentation_status": state,
        "presentation_label": label,
        "presentation_badge_status": badge,
        "attention_required": state == "requires_attention",
        "recovery_action": action or None,
        "recovery_reason": reason or None,
        "quiescence_reason": quiescence or None,
        "wake_condition": wake or None,
    }


# Raw latest-recovery-snapshot keys that ``recovery_presentation`` consults to
# derive an artifact's effective child presentation. The bounded Downloads/
# Dashboard projection selects exactly these as page-scoped facts so it can feed
# the shared owner the same child truth the comprehensive Details projection
# feeds it. Kept here so "which durable facts drive a child presentation" has one
# definition next to the function that reads them.
ARTIFACT_PRESENTATION_SNAPSHOT_KEYS = (
    "quiescence_reason",
    "decision_action",
    "last_applied_action",
    "decision_reason",
    "last_applied_reason",
    "wake_condition",
    "recovery_claim_token",
)


# Every effective status the owner presents by name, with its English label
# (the frontend says ``status.<state>`` in the reader's language, else this
# label): the raw table's, and those recovery truth alone gives. A raw status
# the table does not know is presented as itself, title-cased.
PRESENTATION_LABELS = {
    state: label for state, label, _badge in (
        *_RAW_PRESENTATION.values(), *_WAIT_PRESENTATION.values(), _CAPACITY_WAIT_PRESENTATION,
        _WAITING_FOR_PROVIDER, _INPUT_REQUIRED, _REQUIRES_ATTENTION, _RECOVERING)
}

# Raw statuses whose effective status is decided by the raw status alone,
# whatever else is true of the transfer: a completed transfer is presented
# Done before any other fact is read (``recovery_presentation`` and
# ``_aggregate_presentation`` both decide it first, and no later override
# refines it). Anything else needs the transfer's facts. Lets a search by
# status (``api.operational_downloads``) leave settled history unprojected
# without ever deciding a status itself.
RAW_DECIDED_PRESENTATION = {"completed": _RAW_PRESENTATION["completed"][0]}


def _aggregate_presentation(raw_status, file_presentations, *, paused=False, input_required=False):
    if str(raw_status or "").lower() == "completed":
        return recovery_presentation("completed")
    if paused:
        return recovery_presentation("paused", paused=True)
    if input_required:
        return recovery_presentation(raw_status, input_required=True)
    active = [item for item in file_presentations if item.get("presentation_status") != "completed"]
    if not active:
        return recovery_presentation(raw_status)
    for wanted in ("downloading", "recovering"):
        found = next((item for item in active if item.get("presentation_status") == wanted), None)
        if found:
            return dict(found)
    for wanted in ("waiting_for_provider", "waiting_for_storage", "waiting_for_retry", "waiting_for_executor"):
        found = next((item for item in active if item.get("presentation_status") == wanted), None)
        if found:
            return dict(found)
    # Operator attention is aggregate truth only after no child remains capable
    # of autonomous useful work.
    attention = next((item for item in active if item.get("presentation_status") == "requires_attention"), None)
    if attention and not any(is_autonomous_presentation(item) for item in active):
        return dict(attention)
    return recovery_presentation(raw_status)


# A held artifact's states that are no longer recovering: its error is history.
_SETTLED_ARTIFACT_STATES = frozenset({"completed", "cancelled", "error"})


def wake_retry_at(wake_condition) -> float | None:
    """The time a ``retry_at:<ts>`` recovery wake names, else ``None``."""
    wake = str(wake_condition or "")
    if not wake.startswith("retry_at:"):
        return None
    try:
        return float(wake.removeprefix("retry_at:"))
    except ValueError:
        return None


def failure_selection(transfer_error, requests, artifacts, wake_condition):
    """The one selection of the failure a transfer's reason names, as
    ``(error, scheduled_retry_at)``, or ``None``.

    That failure is the transfer's displayed error when it has one; otherwise
    the failure DownloadPulse is still recovering from: a source whose
    resolution retry is scheduled, else a held file whose acquisition failed.
    ``scheduled_retry_at`` is only ever a real schedule -- that source's own
    retry time, or the recovery projection's ``retry_at:`` wake -- and ``None``
    when no automatic retry is scheduled.

    ``requests`` are ``(state, error, retry_at)`` in the repository's request
    order (``parent_id, ordinal``); ``artifacts`` ``(state, error)`` for the
    transfer's canonical artifacts in id order; ``wake_condition`` is the
    transfer's effective presentation's. An error is whatever its reader holds
    -- the decoded ``NormalizedError`` (Details' Reason) or only its category
    (the presentation) -- and a falsy one is none. Details' Reason and both
    presentation projections select through this alone."""
    if transfer_error:
        return transfer_error, None
    for state, error, retry_at in requests:
        if state == "pending" and error and float(retry_at or 0) > 0:
            return error, float(retry_at)
    for state, error in artifacts:
        if error and state not in _SETTLED_ARTIFACT_STATES:
            return error, wake_retry_at(wake_condition)
    return None


def failure_identity(error) -> str:
    """An opaque identity of one whole ``NormalizedError`` -- its category,
    reporter, native code, diagnostic and every other recorded fact -- that
    names which error it is without saying any of them."""
    import hashlib
    return hashlib.sha256(codec.dump(error).encode("utf-8")).hexdigest()[:32]


def pending_request_failure_sql(transfer_ids: str) -> str:
    """For each transfer in ``transfer_ids`` (an SQL id list or subquery): the
    one request ``failure_selection`` can choose -- the first, in the
    repository's request order, that is pending with an error and a scheduled
    retry -- as ``transfer_id``, ``state``, ``error_category``, ``retry_at``,
    and ``error`` (the whole error, which only Details' Reason decodes:
    ``TransferRepository.failure_reason``)."""
    return f"""SELECT transfer_id, state, error_category, retry_at, error FROM (
        SELECT r.transfer_id, r.state, CASE WHEN json_valid(r.error) THEN json_extract(r.error, '$.category') END AS error_category, r.retry_at, r.error,
               ROW_NUMBER() OVER (PARTITION BY r.transfer_id ORDER BY r.parent_id, r.ordinal, r.id) AS rank
        FROM transfer_requests r
        WHERE r.transfer_id IN ({transfer_ids}) AND r.state = 'pending'
          AND COALESCE(r.error, '') != '' AND COALESCE(r.retry_at, 0) > 0
    ) WHERE rank = 1"""


def _failure_presentation(aggregate, failure) -> dict:
    """The selected failure's category and real schedule for a transfer's
    presentation (``presentation_error_category``,
    ``presentation_retry_at``); both ``None`` once the transfer is settled.
    ``failure`` is ``(transfer category, requests, artifacts)`` for
    ``failure_selection``, each error its category."""
    selected = None
    if aggregate.get("presentation_status") not in _TERMINAL_PRESENTATION:
        transfer_category, requests, artifacts = failure
        selected = failure_selection(transfer_category, requests, artifacts, aggregate.get("wake_condition"))
    category, retry_at = selected if selected else (None, None)
    return {"presentation_error_category": str(category) if category else None,
            "presentation_retry_at": retry_at}


def effective_presentation(
    raw_status,
    file_presentations,
    *,
    paused=False,
    input_required=False,
    current_resource_state=None,
    failure=None,
):
    """The one owner of a transfer's effective presentation for BOTH projections.

    The comprehensive Details projection
    (``TransferRepository.presentation``) and the bounded Downloads/Dashboard
    list projection (``api.operational_downloads.list_operational_torrents``)
    both call this with the same logical inputs — the durable transfer status,
    the per-artifact child presentations (already produced by
    ``recovery_presentation``), the pause / input-required signals, and the
    state of the CURRENT authoritative root provider-resource binding — so the
    three user-facing surfaces can never derive a contradictory processing
    truth for the same durable facts.

    The PREPARING -> "Waiting for provider" override is applied last, and only
    against a generic ``pending``/``processing`` aggregate, so it refines the
    generic pre-provider-work presentation without ever overwriting a
    more-specific one (paused, input-required, a recovery-quiescence
    ``waiting_for_*``, ``recovering``, ``requires_attention``, failure, ...).

    ``failure`` -- ``(transfer error category, requests, artifacts)`` as
    ``failure_selection`` reads them, each error its category -- adds the
    failure the transfer's reason names: ``presentation_error_category`` and
    its real schedule ``presentation_retry_at`` (Details' Reason selects the
    same failure by the same rule).
    """
    aggregate = _aggregate_presentation(
        raw_status, file_presentations, paused=paused, input_required=input_required,
    )
    override = waiting_for_provider_override(
        aggregate.get("presentation_status"), current_resource_state,
    )
    if override:
        aggregate = {**aggregate, **override}
    if failure is not None:
        aggregate = {**aggregate, **_failure_presentation(aggregate, failure)}
    return aggregate


# --------------------------------------------------------------------------- #
# Details-only canonical-object Files presentation.
#
# ``files[]`` / ``file_count`` are, and remain, PHYSICAL transfer-local artifact
# truth -- the rows of ``download_files WHERE torrent_id=?``. They are not
# redefined, re-scoped or recounted here.
#
# ``file_presentations`` is a separate, additive, Details-only READ MODEL: the
# complete canonical-object source/file story the Details Files card shows --
# this transfer's own physical artifacts, the artifacts other transfers durably
# contributed to the canonical object, and the terminal UNVERIFIED associations
# and FAILED contributions (dead sources of a proven cohort) that have no
# artifact at all by design. Nothing here is persisted and nothing
# is inferred: a contributed row exists only because
# ``canonical_candidate_bindings`` -> ``canonical_candidate_origins`` names its
# real contributing artifact, and an association row exists only because the
# equivalence owner durably wrote ``equivalence_disposition='unverified'``
# against an artifact this transfer owns. No URL, host, filename or transfer
# adjacency is ever consulted.
#
# NOTE: the unrelated local named ``file_presentations`` inside
# ``presentation()`` below is the per-artifact recovery-presentation list that
# feeds ``effective_presentation``. It is not this collection.
# --------------------------------------------------------------------------- #

_NATIVE_RELATIONSHIP = "original"
_CONTRIBUTED_RELATIONSHIP = "consolidated"
_UNVERIFIED_RELATIONSHIP = "unverified"
_FAILED_RELATIONSHIP = "failed"
_VERIFIED = "verified"
_UNVERIFIED_STATUS = "unverified"
_FAILED_STATUS = "failed"
_PRESENTATION_FIELDS = ("presentation_status", "presentation_label", "presentation_badge_status")


def _artifact_presentation_id(artifact_id) -> str:
    return f"artifact:{int(artifact_id)}"


def _association_presentation_id(request_id) -> str:
    return f"request:{request_id}"


def _presentation_fields(status) -> dict:
    """The badge triple, from the ONE presentation owner.

    A contributed artifact must read exactly as a native duplicate reads
    ("Duplicate", not a raw lowercase status), so this goes through
    ``recovery_presentation`` rather than restating any label as a literal.
    """
    projection = recovery_presentation(status)
    return {key: projection[key] for key in _PRESENTATION_FIELDS}


def contributed_artifact_refs(candidate_bindings, transfer_id) -> list[tuple]:
    """``(artifact_id, contributing_transfer_id, request_id)`` for every VERIFIED
    artifact another transfer contributed to this transfer's canonical
    artifacts -- each exactly once, in durable binding/origin order.

    The input is the durable ``canonical_candidate_bindings`` ->
    ``canonical_candidate_origins`` projection the canonical repository already
    assembled for Details. Route History is never read, and no candidate URL,
    host or filename participates.
    """
    refs, seen = [], set()
    for binding in candidate_bindings or []:
        for origin in binding.get("origins") or []:
            try:
                artifact_id = int(origin["contributing_artifact_id"])
                contributor = int(origin["contributing_transfer_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if contributor == int(transfer_id) or artifact_id in seen:
                continue
            seen.add(artifact_id)
            refs.append((artifact_id, contributor, origin.get("request_id")))
    return refs


def canonical_file_presentations(files, refs, contributed, associations, *, transfer_id) -> list[dict]:
    """Assemble the Details-only canonical-object Files rows in one
    backend-owned deterministic order:

    1. native physical artifacts, in their durable artifact order;
    2. verified contributed artifacts, in durable binding/origin order;
    3. associations without an artifact, in durable request order: terminal
       UNVERIFIED associations, and FAILED contributions (a dead source kept
       with its exact failure; never executable, never a candidate).

    ``presentation_id`` is the row's render/DOM identity and is always present.
    ``artifact_id`` is the real artifact-MUTATION identity and is ``None`` for
    an association row, which has no artifact. The two are deliberately
    separate: a presentation row must never be able to address an artifact
    operation, and no fake artifact id is ever minted to make one look
    addressable.
    """
    rows = []
    for item in files or []:
        artifact_id = int(item["id"])
        rows.append({
            **item,
            "presentation_id": _artifact_presentation_id(artifact_id),
            "artifact_id": artifact_id,
            "relationship": _NATIVE_RELATIONSHIP,
            "verification_state": _VERIFIED,
            "contributing_transfer_id": int(transfer_id),
        })
    by_id = {int(row["id"]): row for row in contributed or []}
    for artifact_id, contributor, request_id in refs:
        artifact = by_id.get(artifact_id)
        if artifact is None:
            # The durable origin names an artifact that no longer exists. The
            # row is omitted; it is never synthesized from anything else.
            continue
        status = artifact.get("status")
        rows.append({
            "presentation_id": _artifact_presentation_id(artifact_id),
            "artifact_id": artifact_id,
            "request_id": request_id,
            "filename": artifact.get("filename"),
            "size_bytes": artifact.get("size_bytes"),
            "status": status,
            **_presentation_fields(status),
            "relationship": _CONTRIBUTED_RELATIONSHIP,
            "verification_state": _VERIFIED,
            "contributing_transfer_id": contributor,
        })
    for item in associations or []:
        failed = bool(item.get("failure_reason"))
        status = "error" if failed else _UNVERIFIED_STATUS
        rows.append({
            "presentation_id": _association_presentation_id(item["request_id"]),
            # No artifact exists by design, so there is no artifact identity to
            # borrow -- and none is invented.
            "artifact_id": None,
            "request_id": item["request_id"],
            "filename": item.get("filename"),
            # Independently unknown. The canonical artifact's size is a
            # DIFFERENT object's fact and is never borrowed to fill this in.
            "size_bytes": None,
            "status": status,
            **_presentation_fields(status),
            "unverified_reason": item.get("unverified_reason"),
            "failure_reason": item.get("failure_reason"),
            "relationship": _FAILED_RELATIONSHIP if failed else _UNVERIFIED_RELATIONSHIP,
            "verification_state": _FAILED_STATUS if failed else _UNVERIFIED_STATUS,
            "contributing_transfer_id": item.get("contributing_transfer_id"),
        })
    return rows


class WorkStanding(StrEnum):
    """Whether a transfer's work still serves the demand that started it,
    by canonical state (``work_standing``): ``live`` -- it progresses, or is
    only paused; ``completed`` -- done (whether its material is still present
    is the material lookup's answer, ``transfers.filesystem.completed_location``);
    ``ended`` -- it ended (failed, cancelled, deleted, consolidated) or waits on
    the person (an input challenge, or the operator attention recovery
    decided)."""
    LIVE = "live"
    COMPLETED = "completed"
    ENDED = "ended"


# Canonical states in which a transfer's work no longer serves: it ended, or
# it waits on the person's input.
_ENDED_WORK_STATES = frozenset({
    TransferState.FAILED, TransferState.CANCELLED, TransferState.DELETED, TransferState.CONSOLIDATED,
    TransferState.INPUT_REQUIRED,
})


def work_standing_of(transfer, *, waits_on_person=False) -> WorkStanding:
    """``WorkStanding`` of ``transfer`` (a ``Transfer``): completed first, then
    paused (a pause is the person's own and still serves), then the canonical
    end states, then ``waits_on_person`` -- an open input challenge or the
    aggregate operator attention ``recovery_presentation`` decides."""
    if transfer.state == TransferState.COMPLETED:
        return WorkStanding.COMPLETED
    if transfer.paused or transfer.state == TransferState.PAUSED:
        return WorkStanding.LIVE
    if transfer.state in _ENDED_WORK_STATES or waits_on_person:
        return WorkStanding.ENDED
    return WorkStanding.LIVE


class TransferRepository(_CanonicalTransferRepository):
    """Canonical production repository plus safe recovery/source presentation."""

    async def work_standing(self, transfer_id: int) -> WorkStanding | None:
        """Whether ``transfer_id``'s work still serves (``WorkStanding``), or
        ``None``: no such transfer. Decided by canonical state; only a live
        state reads whether it waits on the person (the presentation's own
        ``input_required`` challenge and ``attention_required``)."""
        transfer = await self.get(int(transfer_id))
        if transfer is None:
            return None
        standing = work_standing_of(transfer)
        if standing is not WorkStanding.LIVE or transfer.paused or transfer.state == TransferState.PAUSED:
            return standing
        presented = await self.presentation(int(transfer_id))
        if not presented:
            return None
        return work_standing_of(transfer, waits_on_person=bool(
            presented.get("input_required") or presented.get("attention_required")))

    async def display_names(self, transfer_ids) -> dict[int, str]:
        """Each transfer's human-facing title (``transfer_display_names``)."""
        async with get_db() as db:
            return await transfer_display_names(db, transfer_ids)

    async def display_name_records(self, transfer_ids) -> dict[int, TransferDisplayName]:
        """Each transfer's title with its parts (``transfer_display_name_records``)."""
        async with get_db() as db:
            return await transfer_display_name_records(db, transfer_ids)

    async def _selected_failure(self, transfer_id: int, wake_condition) -> tuple | None:
        """``failure_selection`` over the transfer's candidates read with their
        whole errors: the transfer's error, the one request
        ``pending_request_failure_sql`` chooses, the canonical artifacts."""
        transfer = await self.get(int(transfer_id))
        async with get_db() as db:
            requests = await db.fetchall(pending_request_failure_sql("?"), (int(transfer_id),))
        return failure_selection(
            transfer.error if transfer is not None else None,
            [(row["state"], codec.error(row["error"]), row["retry_at"]) for row in requests],
            [(artifact.state, artifact.error) for artifact in await self.artifacts(int(transfer_id))],
            wake_condition)

    async def failure_reason(self, transfer_id: int, presented) -> tuple | None:
        """The failure Details' Reason names, as ``(error, scheduled_retry_at)``
        with the whole ``NormalizedError``, or ``None``.

        It is the very failure ``presented`` -- this transfer's Details
        presentation, as ``presentation(details=True, error_identity=True)``
        returned it -- selected:
        the same ``failure_selection`` over the same candidates with the same
        wake, so none once the transfer is settled, exactly as the list and
        Details say. It must still be that same error -- its category, its
        schedule and its identity (``presentation_error_identity``, which also
        binds its reporter and native code); one that changed between the two
        reads names nothing, never another failure's words."""
        category = presented.get("presentation_error_category") if isinstance(presented, dict) else None
        identity = presented.get("presentation_error_identity") if isinstance(presented, dict) else None
        if not category or not identity:
            return None
        selected = await self._selected_failure(transfer_id, presented.get("wake_condition"))
        if selected is None or (selected[0].category.value, selected[1], failure_identity(selected[0])) != (
                category, presented.get("presentation_retry_at"), identity):
            return None
        return selected

    async def presentation(self, transfer_id: int, details: bool = False, *,
                            capacity_only_blocked_ids=frozenset(), error_identity: bool = False):
        """``error_identity`` (with ``details``) adds which error the presented
        failure is (``presentation_error_identity``), for Details' Reason
        (``failure_reason``) alone: its selection is a read of its own, made
        only when the Details route asks for it, never per event.

        ``capacity_only_blocked_ids`` (Section 9) is the live set from
        ``transfers.convergence_engine.TransferEngine.capacity_only_blocked_ids``
        -- the REAL dispatch path's own positive record of which artifact ids
        it most recently confirmed are blocked only by execution capacity.
        This repository never holds a live engine reference, so a caller
        that cannot supply it (``application.observability``, an internal
        ``super()`` call, or a repository-only test) simply gets the
        conservative empty-set default: capacity wait is never claimed
        without the execution-admission owner's say-so, which only narrows
        the classification, never widens it.
        """
        result = await super().presentation(transfer_id, details=details)
        if not result:
            return result
        if details:
            await self._overlay_candidate_presentation(result, transfer_id)

        request_kind = ""
        source_kind = ""                            # the input of the candidate in use (see below)
        request_kinds: list[str] = []
        candidate_source = None
        selected_source = None
        selected_provider = ""
        failover_transitions = []
        paused = False
        file_rows = []
        progress_rows = []
        contexts = {}
        contributed_refs = []
        contributed_artifacts = []
        associations = []
        async with get_db() as db:
            root = await db.fetchone(
                """SELECT payload FROM transfer_requests
                    WHERE transfer_id=? AND parent_id IS NULL
                    ORDER BY ordinal,id LIMIT 1""",
                (transfer_id,),
            )
            if root is None:
                root = await db.fetchone(
                    """SELECT payload FROM transfer_requests
                        WHERE transfer_id=? ORDER BY ordinal,id LIMIT 1""",
                    (transfer_id,),
                )
            if root and root.get("payload"):
                try:
                    request_kind = str(codec.request(codec.load(root["payload"])).kind or "").strip().lower()
                except (TypeError, ValueError, KeyError):
                    request_kind = ""
            # A torrent root's provider is its committed ROOT route -- the
            # route routing, promotion and failover read
            # (``_bound_route_provider``), read in this session -- never a
            # child candidate's or an origin's.
            route_provider = _NOT_A_TORRENT_ROOT
            if request_kind in BITTORRENT_REQUEST_KINDS:
                facts = (await self._root_route_facts(db, (transfer_id,))).get(int(transfer_id))
                if facts is not None:
                    route_provider = facts["current"]
            # Any other transfer's file names the root that alone produced its
            # selected source, with THAT root's committed route provider --
            # never the selected candidate's own provider, which may be
            # another root's alternate -- for its per-file provider switch.
            route_roots: dict[int, dict] = {}
            if details and route_provider is _NOT_A_TORRENT_ROOT:
                for root_id, facts in (await self._root_route_facts_by_root(db, (transfer_id,))).get(
                        int(transfer_id), {}).items():
                    for artifact_id in facts["artifacts"]:
                        route_roots[artifact_id] = {"root_id": root_id, "provider_id": facts["current"]}

            # The canonical request kinds of this transfer's ROOT requests.
            # Derived, never stored a second time: the kind already lives in the
            # durable request payload, so it survives a restart on its own. It
            # is the fact that separates the submission CHANNEL (torrents.source
            # -- how the operator handed the work over) from what was actually
            # submitted, which is what "Submitted As" has to report. A transfer
            # may legitimately own several root requests, so this is the DISTINCT
            # set rather than the first row's kind.
            kind_rows = await db.fetchall(
                """SELECT DISTINCT LOWER(COALESCE(json_extract(payload, '$.kind'), '')) AS kind
                     FROM transfer_requests
                    WHERE transfer_id=? AND parent_id IS NULL""",
                (transfer_id,),
            )
            request_kinds = sorted({str(row.get("kind") or "").strip()
                                    for row in kind_rows} - {""})

            pause_row = await db.fetchone(
                "SELECT paused FROM transfer_pause_intents WHERE torrent_id=?", (transfer_id,)
            )
            paused = bool(pause_row and pause_row.get("paused"))

            # Durable state of the CURRENT authoritative root provider-resource
            # binding only: the root request's own ``resource`` payload id is
            # matched against this transfer's binding row (transfer-scoped, so a
            # predecessor/tombstoned resource on another transfer is excluded;
            # ``resource_key`` NULL is the pre-split historical form where the
            # primary key is the canonical id). Never "any PREPARING resource".
            current_resource_state = None
            resource_row = await db.fetchone(
                """SELECT pr.state AS resource_state
                     FROM transfer_requests r
                     JOIN provider_resources pr
                       ON pr.transfer_id = r.transfer_id
                      AND (pr.resource_key = json_extract(r.resource, '$.id')
                           OR (pr.resource_key IS NULL
                               AND pr.id = json_extract(r.resource, '$.id')))
                    WHERE r.transfer_id = ? AND r.parent_id IS NULL AND r.resource IS NOT NULL
                    ORDER BY r.ordinal, r.id LIMIT 1""",
                (transfer_id,),
            )
            if resource_row:
                current_resource_state = resource_row.get("resource_state")
            # Files held for an operator switch's landing wait for that
            # switch's provider (``recovery_presentation``).
            replacement_held = await self._replacement_held_artifacts(db, (transfer_id,))
            file_rows = await db.fetchall(
                """SELECT id,torrent_id,request_id,status,size_bytes,blocked,mirror_state,
                          recovery_failures,recovery_refreshes,
                          CASE WHEN json_valid(normalized_error) THEN json_extract(normalized_error,'$.category') END AS error_category
                    FROM download_files WHERE torrent_id=? ORDER BY id""", (transfer_id,)
            )
            # The source whose scheduled resolution retry a reason may name
            # (``failure_selection``): only its category.
            failure_requests = await db.fetchall(pending_request_failure_sql("?"), (transfer_id,))
            # DP-valid material per artifact: the only completion truth.
            progress_rows = await db.fetchall(
                """SELECT m.artifact_id,m.valid_ranges,m.member_ranges FROM artifact_material_state m
                    JOIN download_files f ON f.id=m.artifact_id WHERE f.torrent_id=?""", (transfer_id,)
            )
            # In-flight execution activity that is not material (never completion).
            execution_row = await db.fetchone(active_execution_progress_sql("f.torrent_id = ?"), (transfer_id,))

            # The source shown is the candidate in use, read as the input it came
            # from (candidate_input_sql); with none in use, the root request.
            # Magnet/torrent identities are never replaced by provider-generated
            # HTTP descendants: those are contributed by the magnet/torrent.
            source_kind = await _candidate_input_kind(
                db, transfer_id, completed=str(result.get("status") or "").strip().lower() == "completed") or request_kind
            if source_kind not in BITTORRENT_REQUEST_KINDS:
                if str(result.get("status") or "").strip().lower() == "completed":
                    row = await db.fetchone(
                        """SELECT p.candidate_source FROM execution_attempt_provenance p
                            JOIN execution_attempts e ON e.id=p.execution_attempt_id
                            WHERE p.transfer_id=? AND p.delivered=1
                            ORDER BY e.updated_at DESC,p.ordinal DESC,e.id DESC LIMIT 1""",
                        (transfer_id,),
                    )
                    if row:
                        candidate_source = _decode_source(row.get("candidate_source"))

                if _candidate_source(candidate_source) is None:
                    row = await db.fetchone(
                        """SELECT p.candidate_source FROM download_files f
                            JOIN execution_attempt_provenance p ON p.execution_attempt_id=f.execution_attempt_id
                            WHERE f.torrent_id=? AND f.execution_attempt_id IS NOT NULL
                              AND COALESCE(f.mirror_state,'')!='standby'
                            ORDER BY f.updated_at DESC,p.ordinal DESC,f.id DESC LIMIT 1""",
                        (transfer_id,),
                    )
                    if row:
                        candidate_source = _decode_source(row.get("candidate_source"))

                if _candidate_source(candidate_source) is None:
                    row = await db.fetchone(
                        """SELECT candidate_summary FROM route_attempt_provenance
                            WHERE transfer_id=? ORDER BY ordinal DESC,updated_at DESC LIMIT 1""",
                        (transfer_id,),
                    )
                    if row:
                        try:
                            candidates = codec.load(row.get("candidate_summary"), [])
                        except (TypeError, ValueError, KeyError):
                            candidates = []
                        if isinstance(candidates, list):
                            for candidate in candidates:
                                source = candidate.get("source") if isinstance(candidate, dict) else None
                                if _candidate_source(source) is not None:
                                    candidate_source = source
                                    break

            # The bound candidate of the artifact that is currently (or next)
            # being fetched is the authoritative ACTIVE source of a transfer that
            # is not yet completed; a completed transfer keeps the delivered
            # provenance resolved above.
            if str(result.get("status") or "").lower() != "completed":
                selected_row = await db.fetchone(
                    """SELECT b.source_scope,b.source_key,b.provider_id
                        FROM download_files f
                        JOIN canonical_candidate_bindings b
                          ON b.canonical_artifact_id=f.id
                         AND b.candidate_order=f.selected_candidate+1
                        WHERE f.torrent_id=? AND COALESCE(f.mirror_state,'')!='standby'
                          AND f.status NOT IN ('completed','cancelled','duplicate')
                        ORDER BY CASE f.status WHEN 'downloading' THEN 0 WHEN 'paused' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,
                          f.updated_at DESC,f.id DESC LIMIT 1""",
                    (transfer_id,),
                )
                if selected_row:
                    selected_source = {"scope": selected_row.get("source_scope"), "key": selected_row.get("source_key")}
                    selected_provider = str(selected_row.get("provider_id") or "")

            if details:
                for event_row in await db.fetchall(
                    """SELECT detail,created_at FROM application_events
                        WHERE transfer_id=? AND kind='manual_candidate_failover' ORDER BY id""",
                    (transfer_id,),
                ):
                    try:
                        item = json.loads(event_row.get("detail") or "{}")
                    except (TypeError, ValueError):
                        continue
                    if isinstance(item, dict):
                        item["created_at"] = event_row.get("created_at")
                        failover_transitions.append(item)

                # Canonical-object Files presentation (Details only), read in the
                # session presentation() already owns. Both reads are bounded and
                # set-based: one IN() over the durably named contributing
                # artifacts, one over the durable equivalence associations. There
                # is no per-row source archaeology and no N+1.
                contributed_refs = contributed_artifact_refs(result.get("candidate_bindings"), transfer_id)
                if contributed_refs:
                    placeholders = ",".join("?" for _ in contributed_refs)
                    contributed_artifacts = [dict(row) for row in await db.fetchall(
                        f"""SELECT id,filename,size_bytes,status FROM download_files
                            WHERE id IN ({placeholders})""",
                        tuple(ref[0] for ref in contributed_refs),
                    )]
                # Exactly the durable predicate the canonical-object Route History
                # projection uses for a terminal association: a request the
                # equivalence owner durably marked 'unverified' against an
                # artifact THIS transfer owns. Its name is the durable request's
                # own name -- never a URL, host or filename guess.
                for row in await db.fetchall(
                    """SELECT r.id AS request_id,r.transfer_id AS contributing_transfer_id,
                        r.equivalence_disposition,r.equivalence_reason,r.payload FROM transfer_requests r
                        JOIN download_files f ON f.id=r.equivalence_target_artifact_id
                        WHERE (r.equivalence_disposition='unverified'
                               OR (r.equivalence_disposition='failed_contribution' AND r.state='failed'))
                        AND r.transfer_id!=?
                        AND f.torrent_id=? AND COALESCE(f.mirror_state,'')!='standby'
                        ORDER BY r.transfer_id,r.ordinal,r.id""",
                    (transfer_id, transfer_id),
                ):
                    try:
                        name = codec.request(codec.load(row["payload"])).name
                    except (TypeError, ValueError, KeyError):
                        name = None
                    failed = row["equivalence_disposition"] == "failed_contribution"
                    associations.append({
                        "request_id": row["request_id"],
                        "contributing_transfer_id": int(row["contributing_transfer_id"]),
                        "unverified_reason": None if failed else (row["equivalence_reason"] or None),
                        "failure_reason": (row["equivalence_reason"] or "failed") if failed else None,
                        "filename": name or None,
                    })

            # Presentation already owns this DB session. Reuse it for durable
            # recovery snapshots instead of opening one fresh SQLite connection
            # per artifact through recovery_context(). Details need every child;
            # list rows can omit completed-child recovery history because the
            # completed presentation is independent of recovery context.
            snapshot_reader = getattr(self, "_recovery_snapshot", None)
            if callable(snapshot_reader):
                for row in file_rows:
                    if not details and str(row.get("status") or "").lower() == "completed":
                        continue
                    artifact_id = int(row["id"])
                    try:
                        contexts[artifact_id] = await snapshot_reader(db, artifact_id, row=row)
                    except (KeyError, TypeError, ValueError):
                        contexts[artifact_id] = {}

        retained = {int(row["artifact_id"]): mat.total(mat.decode(row["valid_ranges"]))
                    + sum(mat.total(ranges) for _member, ranges in mat.decode_members(row["member_ranges"])[0])
                    for row in progress_rows}
        for row in file_rows:
            if str(row.get("status") or "").lower() == "completed" and int(row.get("size_bytes") or 0) > 0:
                retained[int(row["id"])] = max(retained.get(int(row["id"]), 0), int(row["size_bytes"]))

        challenge = bool(result.get("input_required"))
        file_presentations = []
        file_projection = {}
        voting_presentations = []
        total_expected = 0
        total_retained = 0
        size_unknown = False
        for row in file_rows:
            artifact_id = int(row["id"])
            # Section 9: the only fact consulted for capacity-wait is whether
            # the REAL dispatch path put this exact artifact id in
            # capacity_only_blocked_ids -- no re-derivation of candidate,
            # provider, executor, or storage state here.
            projection = recovery_presentation(
                row.get("status"), contexts.get(artifact_id), paused=paused, input_required=challenge,
                capacity_only_blocked=artifact_id in capacity_only_blocked_ids,
                awaiting_switched_provider=artifact_id in replacement_held,
            )
            retained_bytes = max(0, retained.get(artifact_id, 0))
            expected_bytes = max(0, int(row.get("size_bytes") or 0))
            projection["retained_bytes"] = min(retained_bytes, expected_bytes) if expected_bytes else retained_bytes
            file_projection[artifact_id] = projection
            file_presentations.append(projection)
            # Only a canonical actionable artifact may vote in the transfer's
            # aggregate presentation truth (Section 7); a blocked, standby, or
            # non-request-bound row is still projected above for Details but
            # is excluded here.
            if is_canonical_artifact_row(row):
                voting_presentations.append(projection)
            if not bool(row.get("blocked")) and str(row.get("mirror_state") or "") != "standby":
                total_expected += expected_bytes
                total_retained += projection["retained_bytes"]
                size_unknown = size_unknown or (
                    str(row.get("status") or "").lower() != "completed"
                    and SizeKnowledge.durable(row.get("size_bytes"), row.get("size_knowledge")) == SizeKnowledge.UNKNOWN)

        transfer_error = result.get("error") if isinstance(result.get("error"), dict) else {}
        result.update(effective_presentation(
            result.get("status"), voting_presentations,
            paused=paused, input_required=challenge,
            current_resource_state=current_resource_state,
            failure=(transfer_error.get("category"),
                     [(row["state"], row["error_category"], row["retry_at"]) for row in failure_requests],
                     [(row["status"], row["error_category"]) for row in file_rows if is_canonical_artifact_row(row)]),
        ))
        if details and error_identity:
            # Which error that is (``failure_identity``), for Details' Reason
            # (``failure_reason``): never more than an opaque identity.
            selected = (await self._selected_failure(transfer_id, result.get("wake_condition"))
                        if result.get("presentation_error_category") else None)
            result["presentation_error_identity"] = (
                failure_identity(selected[0]) if selected is not None
                and (selected[0].category.value, selected[1]) == (result["presentation_error_category"],
                                                                  result.get("presentation_retry_at")) else None)
        if str(result.get("status") or "").lower() == "consolidated":
            # A settled contributor reads as a verified merge only when every
            # settled material leaf is a proven member
            # (``transfers.canonical.consolidation_presentation``, the
            # settlement's own leaf walk): never from the lifecycle status
            # alone. Otherwise the same terminal ``consolidated`` presentation
            # status (filters, Statistics and notifications read the raw
            # status, untouched), in the caution tone, saying which: proof
            # still scheduled for every unproven leaf ("Match pending"), or
            # not verified. ``unverified_association_count`` stays the durable
            # count of associations an operator Retry reconsiders -- never
            # derived from the label.
            shown = await consolidation_presentation(transfer_id)
            result["consolidation_presentation"] = shown
            result["unverified_association_count"] = await unverified_association_count(transfer_id)
            if shown != CONSOLIDATION_ESTABLISHED:
                result["presentation_label"] = (_MATCH_PENDING_CONSOLIDATION_LABEL
                                                if shown == CONSOLIDATION_MATCH_PENDING
                                                else _UNVERIFIED_CONSOLIDATION_LABEL)
                result["presentation_badge_status"] = "partial"
            # ``consolidation`` (Details' relation, the Activity Log group
            # head and ``CanonicalOwnership.consolidation``) stays the
            # lifecycle relation: "complete" once settled, with the proven
            # members in ``artifact_mappings``. What the settlement is shown
            # as is ``consolidation_presentation`` alone.
        result["retained_bytes"] = total_retained
        # How many files it actually has, as ``transfer_files`` lists them.
        result["actual_file_count"] = len(voting_presentations)
        result["active_execution_progress"], result["active_execution_basis"] = active_execution_projection(
            execution_row)
        if str(result.get("status") or "").lower() == "completed":
            result["progress"] = 100.0
        elif size_unknown:
            # No trustworthy total yet: DP-valid bytes stay available
            # (``retained_bytes``); a percentage does not exist.
            result["progress"] = None
        elif total_expected > 0:
            # Exactly DP-valid material over expected bytes: a real rollback
            # moves this backward by exactly the invalidated amount.
            result["progress"] = min(100.0, total_retained / total_expected * 100.0)
        else:
            result["progress"] = 0.0

        if details and result.get("files"):
            for item in result["files"]:
                artifact_id = int(item["id"])
                if artifact_id in route_roots:
                    item["route_root"] = route_roots[artifact_id]
                projection = file_projection.get(artifact_id, recovery_presentation(item.get("status")))
                item.update(projection)
                retained_bytes = int(projection.get("retained_bytes") or 0)
                item["retained_bytes"] = retained_bytes
                size = max(0, int(item.get("size_bytes") or 0))
                if str(item.get("status") or "").lower() == "completed":
                    item["progress"] = 100.0
                elif size > 0:
                    item["progress"] = min(100.0, retained_bytes / size * 100.0)
                elif SizeKnowledge.durable(item.get("size_bytes"), item.get("size_knowledge")) == SizeKnowledge.UNKNOWN:
                    item["progress"] = None  # unavailable, never a fabricated 0%
                if item.get("presentation_status") != "downloading":
                    item["download_speed"] = 0

        result["request_kinds"] = request_kinds
        result["display_name"], result["display_name_parts"] = (
            await self.display_name_records((transfer_id,))).get(int(transfer_id), (None, None))
        if route_provider is not _NOT_A_TORRENT_ROOT:
            result["route_provider_id"] = route_provider
        result["current_source_identity"] = public_source_identity(source_kind or request_kind, candidate_source)
        if _candidate_source(selected_source) is not None:
            result["current_source_identity"] = public_source_identity(source_kind or request_kind, selected_source)
        if selected_provider:
            result["current_provider_id"] = selected_provider

        if details and isinstance(result.get("files"), list):
            for file in result["files"]:
                state = str(file.get("status") or "").lower()
                candidates = file.get("acquisition_candidates")
                if not isinstance(candidates, list):
                    continue
                for candidate in candidates:
                    if not isinstance(candidate, dict):
                        continue
                    selected = bool(candidate.get("is_selected"))
                    candidate["is_active"] = selected
                    # Historical execution failure is truthful provenance, not a
                    # permanent capability verdict. The write path revalidates the
                    # exact bound candidate/provider before switching, so the UI
                    # must not suppress a retry solely because an older attempt failed.
                    candidate["switch_eligible"] = not selected and switch_eligible(
                        state, file.get("quiescence_reason"))
            result["manual_candidate_failovers"] = failover_transitions

        if details:
            # Assembled last, so the native rows carry the SAME fully-overlaid
            # artifact truth files[] carries -- one candidate owner, one
            # presentation owner, no second computation. Contributed and
            # association rows deliberately carry no candidate_count /
            # acquisition_candidates / source_candidates: verified candidate
            # membership and failover remain the canonical artifact's alone.
            result["file_presentations"] = canonical_file_presentations(
                result.get("files"), contributed_refs, contributed_artifacts, associations,
                transfer_id=transfer_id,
            )
            result["execution_contributors"] = await self.execution_contributors(transfer_id)
        return result

    async def transfer_files(self, transfer_id: int, *, offset: int, limit: int,
                             capacity_only_blocked_ids=frozenset()) -> dict | None:
        """One bounded page of a transfer's actual files, for the lists'
        read-only disclosure; ``None`` when there is no such transfer.

        A file is a canonical artifact (``canonical_artifact_membership_sql``),
        in artifact order: never a link, mirror, alias or association. Each
        carries only its identity, name, the same status Details gives it
        (``recovery_presentation``), the failure that status names with its
        real schedule (``failure_selection`` over this file alone; the
        category only, never the error's words) and progress from its own
        facts alone: verified material of its own size, and its own writer's
        in-flight figure. What is not known stays ``None``. The number of
        reads is fixed, whatever the number of files."""
        async with get_db() as db:
            transfer = await db.fetchone(
                """SELECT t.id,COALESCE((SELECT paused FROM transfer_pause_intents WHERE torrent_id=t.id),0) AS paused,
                          EXISTS(SELECT 1 FROM transfer_input_challenges WHERE transfer_id=t.id) AS challenged,
                          (SELECT COUNT(*) FROM download_files f
                            WHERE f.torrent_id=t.id AND """ + canonical_artifact_membership_sql() + """) AS total
                     FROM torrents t WHERE t.id=?""", (transfer_id,))
            if transfer is None:
                return None
            rows = await db.fetchall(
                "SELECT f.id,f.filename,f.status,f.size_bytes,f.size_knowledge,CASE WHEN json_valid(f.normalized_error)"
                " THEN json_extract(f.normalized_error,'$.category') END AS error_category,"
                + ",".join(f"rs.{key}" for key in ARTIFACT_PRESENTATION_SNAPSHOT_KEYS)
                + """ FROM download_files f LEFT JOIN artifact_recovery_state rs ON rs.artifact_id=f.id
                     WHERE f.torrent_id=? AND """ + canonical_artifact_membership_sql()
                + " ORDER BY f.id LIMIT ? OFFSET ?", (transfer_id, limit, offset))
            ids = [int(row["id"]) for row in rows]
            held = await self._replacement_held_artifacts(db, (transfer_id,), ids)
            material = await self._valid_material_bytes(db, ids)
            executing = {int(row["artifact_id"]): row for row in await db.fetchall(
                active_execution_progress_sql(f"f.id IN ({','.join('?' * len(ids))})", per_artifact=True),
                tuple(ids))} if ids else {}
        files = []
        for row in rows:
            artifact_id, size = int(row["id"]), max(0, int(row["size_bytes"] or 0))
            shown = recovery_presentation(
                row["status"], {key: row[key] for key in ARTIFACT_PRESENTATION_SNAPSHOT_KEYS},
                paused=bool(transfer["paused"]), input_required=bool(transfer["challenged"]),
                capacity_only_blocked=artifact_id in capacity_only_blocked_ids,
                awaiting_switched_provider=artifact_id in held)
            if str(row["status"] or "").lower() == "completed":
                progress = 100.0
            elif size > 0:
                progress = min(100.0, material.get(artifact_id, 0) / size * 100.0)
            else:
                progress = (None if SizeKnowledge.durable(row["size_bytes"], row["size_knowledge"])
                            == SizeKnowledge.UNKNOWN else 0.0)
            active, basis = active_execution_projection(executing.get(artifact_id))
            # Held by a pause or a question, it has no next attempt to name, as the transfer has none.
            wake = None if transfer["paused"] or transfer["challenged"] else shown["wake_condition"]
            files.append({
                "id": artifact_id, "filename": row["filename"], "status": row["status"],
                **{key: shown[key] for key in ("presentation_status", "presentation_label",
                                               "presentation_badge_status", "quiescence_reason")},
                **_failure_presentation({**shown, "wake_condition": wake},
                                        (None, (), ((row["status"], row["error_category"]),))),
                "progress": progress, "active_execution_progress": active, "active_execution_basis": basis,
            })
        return {"total": int(transfer["total"]), "offset": offset, "files": files}

    async def execution_contributors(self, transfer_id: int) -> list[dict] | None:
        """The sources each artifact's most recent execution attempt that
        reported any (``execution_attempts.contributors``) says its data came
        from, with the attempt it belongs to. ``None`` when no attempt of the
        transfer reported (unknown); ``[]`` when the reporting attempts name
        no source. Recorded evidence only -- never configuration."""
        async with get_db() as db:
            rows = await db.fetchall(
                """SELECT e.id, e.artifact_id, e.contributors FROM execution_attempts e
                   JOIN download_files f ON f.id = e.artifact_id
                   WHERE f.torrent_id = ? AND e.contributors IS NOT NULL
                   ORDER BY e.artifact_id, e.created_at DESC, e.rowid DESC""", (int(transfer_id),))
        latest: dict[int, dict] = {}
        for row in rows:
            latest.setdefault(int(row["artifact_id"]), row)
        if not latest:
            return None
        contributors = []
        for artifact_id, row in sorted(latest.items()):
            for item in codec.load(row["contributors"], []) or []:
                if isinstance(item, dict):
                    contributors.append({"attempt_id": str(row["id"]), "artifact_id": artifact_id,
                                         "identity": str(item.get("identity") or ""),
                                         "label": str(item.get("label") or ""),
                                         "reported": str(item.get("reported") or ""),
                                         "approximate_bytes": item.get("approximate_bytes")})
        return contributors


async def transfer_display_names(db, transfer_ids, *, provisional: bool = True) -> dict[int, str]:
    """Each transfer's human-facing title as English text
    (``transfer_display_name_records``)."""
    return {transfer_id: name.text for transfer_id, name in (
        await transfer_display_name_records(db, transfer_ids, provisional=provisional)).items()}


async def transfer_group_heads(db, transfer_ids) -> dict[int, dict]:
    """Each transfer's Activity Log group header (``db.event_journal``'s
    By-item view), read only on the caller's connection: its CURRENT title
    as the Downloads list says it (``transfer_display_name_records``:
    ``name`` and ``name_parts``), whether it is still available (not
    deleted, as an event's ``transfer_available``), and, once it is fully
    consolidated, the one transfer it was merged into -- the rule of the
    transfer projection's ``consolidation.consolidated_into``: its
    consolidations' single canonical transfer, else None. A transfer with no
    row is absent."""
    ids = sorted({int(item) for item in transfer_ids})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    statuses = {int(row["id"]): row["status"] for row in await db.fetchall(
        f"SELECT id, status FROM torrents WHERE id IN ({marks})", ids)}
    consolidated = [transfer_id for transfer_id, status in statuses.items() if status == "consolidated"]
    targets: dict[int, set[int]] = {}
    if consolidated:
        rows = await db.fetchall(
            f"""SELECT a.source_transfer_id, c.torrent_id AS canonical_transfer_id
                FROM artifact_consolidations a JOIN download_files c ON c.id=a.canonical_artifact_id
                WHERE a.source_transfer_id IN ({",".join("?" for _ in consolidated)})""", consolidated)
        for row in rows:
            targets.setdefault(int(row["source_transfer_id"]), set()).add(int(row["canonical_transfer_id"]))
    names = await transfer_display_name_records(db, statuses)
    heads = {}
    for transfer_id, status in statuses.items():
        name = names.get(transfer_id)
        owners = targets.get(transfer_id, set())
        heads[transfer_id] = {
            "name": name.text if name else None,
            "name_parts": name.parts if name else None,
            "available": status != "deleted",
            "consolidated_into": next(iter(owners)) if len(owners) == 1 else None,
        }
    return heads


# A root request's states once resolving it is over without a title: failed
# for good (``retry_at`` 0) or skipped for an alternate. Anything else --
# pending (a retry it will make on its own included), resolving, waiting,
# materializing, resolved -- is still on its way to one.
_ROOT_RESOLUTION_STOPPED = frozenset({"failed", "skipped"})

# Each transfer's ROOT requests, as ``submitted_roots`` reads them: one JSON
# array per root, ``[ordinal, id, payload, alternative_group, state]``, in no
# particular order (``submitted_roots`` orders them).
SUBMITTED_ROOTS_SQL = """json_group_array(json_array(r.ordinal, r.id, r.payload, r.alternative_group, r.state))"""


def submitted_roots(roots, transfer_status) -> SubmittedRoots:
    """What a transfer's submission says about its title
    (``transfers.display_name.SubmittedRoots``), from its ROOT requests
    ``roots`` -- ``(ordinal, id, payload, alternative_group, state)`` each,
    any order -- and its raw ``transfer_status``. Members are the links in
    submission order, a row of alternates said once by its first link,
    exactly as admission named the transfer (``submit_links``). Resolution
    has definitively stopped when the transfer was cancelled, or every root
    has stopped and at least one failed: an operator's Retry puts a failed
    root back to pending, so the title is pending again. Facts only; the
    raw error or effective status never decides it."""
    ordered = sorted((tuple(root) for root in roots or () if root and len(root) >= 5),
                     key=lambda root: (int(root[0] or 0), str(root[1] or "")))
    members, groups = [], set()
    for _ordinal, _id, payload, group, _state in ordered:
        if group is not None:
            if group in groups:
                continue
            groups.add(group)
        try:
            link = codec.request(codec.load(payload)).payload
        except (TypeError, ValueError, KeyError):
            link = None
        members.append(link if isinstance(link, str) else "")
    states = [str(root[4] or "") for root in ordered]
    stopped = str(transfer_status or "").strip().lower() == "cancelled" or bool(
        states and all(state in _ROOT_RESOLUTION_STOPPED for state in states) and "failed" in states)
    return SubmittedRoots(tuple(members), stopped)


async def transfer_display_name_records(db, transfer_ids, *,
                                        provisional: bool = True) -> dict[int, TransferDisplayName]:
    """Each transfer's human-facing title, as the Downloads list derives it
    (``api.operational_downloads``): ``transfer_display_name`` over
    the filenames of its current canonical artifacts in artifact order, its
    root request kind deciding whether a torrent/magnet root name is its
    identity, and its durable ``name`` the fallback (while that name is still
    its submission's placeholder, the provisional title over its root
    requests, ``submitted_roots`` and ``transfers.display_name
    .provisional_name``). Read on the caller's open
    connection ``db`` (the event journal names an event inside the transaction
    that records it). Read only -- the submitted name, requests and files are
    never rewritten. ``provisional=False`` (the journal, which records the
    name a transfer has, never a projected English label) leaves a link's
    placeholder as it is."""
    ids = sorted({int(item) for item in transfer_ids})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    names = await db.fetchall(f"SELECT id, name, status FROM torrents WHERE id IN ({marks})", ids)
    submitted = {int(row["transfer_id"]): row["roots"] for row in await db.fetchall(
        f"""SELECT r.transfer_id, {SUBMITTED_ROOTS_SQL} AS roots FROM transfer_requests r
            WHERE r.transfer_id IN ({marks}) AND r.parent_id IS NULL GROUP BY r.transfer_id""", ids)} if provisional else {}
    roots = await db.fetchall(
        f"""SELECT transfer_id, payload FROM (
                SELECT transfer_id, payload, ROW_NUMBER() OVER (
                    PARTITION BY transfer_id
                    ORDER BY CASE WHEN parent_id IS NULL THEN 0 ELSE 1 END, ordinal, id) AS position
                FROM transfer_requests WHERE transfer_id IN ({marks}))
            WHERE position=1""", ids)
    files = await db.fetchall(
        f"""SELECT f.torrent_id, f.filename FROM download_files f
            WHERE f.torrent_id IN ({marks}) AND {canonical_artifact_membership_sql("f")}
            ORDER BY f.torrent_id, f.id""", ids)
    kinds = {}
    for row in roots:
        try:
            request = codec.request(codec.load(row["payload"]))
            kinds[int(row["transfer_id"])] = str(request.kind or "").strip().lower()
        except (TypeError, ValueError, KeyError):
            kinds[int(row["transfer_id"])] = ""
    filenames: dict[int, list[str]] = {}
    for row in files:
        filenames.setdefault(int(row["torrent_id"]), []).append(row["filename"])
    return {int(row["id"]): transfer_display_name(
                filenames.get(int(row["id"]), []), root_name=row["name"],
                root_is_canonical_identity=public_source_identity(
                    kinds.get(int(row["id"]), "")).get("kind") in {"magnet", "torrent_file"},
                root_source=submitted_roots(codec.load(submitted[int(row["id"])]), row["status"])
                if int(row["id"]) in submitted else None)
            for row in names}
