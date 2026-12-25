"""Submission-cohort canonicalization barrier for weak bounded evidence.

Cohort state is reconstructed from durable request/resolution/canonical records on
every pass. The only additional durable state owned here is a bounded, neutral
proof-retry disposition stored on the existing request lifecycle record. Remote
evidence is always gathered before canonical ownership mutation.
"""
from __future__ import annotations

import hashlib
import json

from dataclasses import dataclass, replace
import logging
from types import SimpleNamespace

from db.database import LOOKUP_INDEX_STEP, get_db
from transfers.errors import TransferError
from transfers.models import ExecutionSubject
from transfers.mirrors import (
    REMOTE_CAPACITY_REASON, EvidenceContext, EvidenceFailureClass, EvidenceKind, EquivalenceEvidence, logical_key,
    NAME_INDEPENDENT_UNPROVEN, integrity_veto, material_evidence, material_reference, requires_sampling,
    self_evidence, shared_evidence,
)


logger = logging.getLogger(__name__)
_PENDING_STATES = {
    "pending", "resolving", "waiting", "waiting_parent",
}
_PROOF_RETRY_BUDGET = 2
_PROOF_RETRY_DELAY_CAP = 1.0
# TEMPORARILY_UNPROVEN (a transient proof failure, ``EvidenceFailureClass
# .TRANSIENT``) outlives the short automatic budget: the hold stays, and the
# one durable scheduler seam (MATERIALIZING + ``retry_at``) brings it back for
# ONE ordinary proof at a low, doubling frequency -- never a hot loop, never a
# second scheduler -- for a bounded series (about three hours), after which it
# is the terminal fail-closed hold every STRUCTURALLY_UNPROVABLE hold is from
# the start. A source too busy to answer (``REMOTE_CAPACITY_REASON``) is not
# one of the series: the hold stays scheduled. Operator retry reopens either (``reopen_unverified_associations``).
_RECONSIDER_BASE_SECONDS = 60.0
_RECONSIDER_CAP_SECONDS = 3600.0
_RECONSIDER_LIMIT = 8

# DP 1.0.12 canonical equivalence/lifecycle correction, Section 4: these are
# the only durable equivalence_disposition values that authorize the caller
# (transfers._engine_recovery.TransferEngine._materialize) to allocate an
# ordinary independent physical writer -- each one reflects AFFIRMATIVE
# evidence (a genuinely proven distinction, an explicit prior release, or a
# structurally non-pairing candidate), never mere absence of proof.
_INDEPENDENT_DISPOSITIONS = frozenset({"released", "independent", "contradictory"})
# The subset that records an AFFIRMATIVE decision that this request's own
# source is distinct (never a mere cohort release). Read by parent lifecycle
# voting (``transfers._repository_base._slot_delivered_elsewhere``): a failed
# artifact whose request was proven distinct keeps its FAILED vote even when a
# same-slot artifact completed.
_PROVEN_DISTINCT_DISPOSITIONS = frozenset({"independent", "contradictory"})
# "exhausted" means automatic proof attempts stopped while identity remains
# UNRESOLVED -- it must never be read as permission to materialize. A held
# request stays in durable MATERIALIZING state; only later affirmative
# evidence (recovered) or an explicit release event can move it forward.
#
# "unverified" is the terminal form of the same hold when the unresolved proof
# was attempted against EXACTLY ONE plausible canonical artifact: automatic
# proof acquisition is finished, equivalence remains unproven, an independent
# writer stays forbidden, and the request is durably associated with that one
# artifact (``equivalence_target_artifact_id``) for lifecycle/presentation
# only. It is NOT canonical membership: it never creates a candidate binding,
# a canonical origin, a consolidation row, a writer, or failover eligibility.
# With no single plausible target (none, or several) the hold stays
# "exhausted" -- a target is never guessed.
_UNVERIFIED_DISPOSITION = "unverified"
_HELD_DISPOSITIONS = frozenset({"exhausted", _UNVERIFIED_DISPOSITION})


def artifact_withdrawn(row) -> bool:
    """Whether an operator withdrew this artifact (a ``download_files`` row):
    cancelled, by ``TransferEngine.cancel_artifact``, on the attempt it is
    still cancelled on (``withdrawn_attempt``). A native or internal cancel is
    never a withdrawal, and a revived artifact's new attempt voids one. The
    one definition every reader uses -- the owning transfer's completion
    obligation (``aggregate_lifecycle``), a consolidated dependant's delivery
    (``external.service``) and, as ``target_gone_sql``, a held association."""
    return (row["status"] == "cancelled" and row["withdrawn_attempt"] is not None
            and row["withdrawn_attempt"] == (row["execution_attempt_id"] or ""))


def target_gone_sql(alias: str) -> str:
    """SQL: the artifact ``alias`` will never deliver -- it terminally failed
    (``error``) or its operator withdrew it (``artifact_withdrawn``, the same
    predicate). An UNVERIFIED association held against such a target is
    stale: its premise ("the object already has its writer there") is gone."""
    return (f"({alias}.status='error' OR ({alias}.status='cancelled' AND {alias}.withdrawn_attempt IS NOT NULL "
            f"AND {alias}.withdrawn_attempt=COALESCE({alias}.execution_attempt_id,'')))")
# "failed_contribution" is the association of a DEAD source -- a request whose
# resolution permanently failed (``policy.dead_source``) -- with the one
# canonical artifact its own submission cohort was proven to be
# (``transfers.canonical.CanonicalOwnership``): operator hygiene, never
# equivalence. The request stays FAILED with its exact error, never becomes a
# candidate, binding, origin, consolidation row or writer, and only stops
# voting its transfer FAILED. With the other dispositions it completes the
# four canonical relations a source can have:
#   * executable alternate  -- a bound candidate ("recovered");
#   * failed contribution   -- this;
#   * unverified contribution -- "unverified" above;
#   * independent           -- "contradictory"/"independent" (affirmative).
_FAILED_CONTRIBUTION_DISPOSITION = "failed_contribution"
# "provisional" is the honest disposition of the ONE bootstrap writer admitted
# when bounded self-proof exhausted with no canonical writer anywhere and the
# evidence class is eligible (``EquivalenceEvidence
# .eligible_for_provisional_writer_after_exhaustion``). It authorizes exactly
# that request's own physical writer and nothing else: identity stays UNKNOWN
# (it is deliberately not an ``_INDEPENDENT_DISPOSITIONS`` member, so it never
# reads as proven independence and never releases a cohort), and every later
# sibling still goes through the ordinary mapping/attach/hold machinery against
# the artifact it created.
_PROVISIONAL_DISPOSITION = "provisional"


class MappingOutcome(str):
    """What one incoming request's proof established against the canonical set.

    These are qualitatively different facts, kept as distinct states and
    consumed independently by the writer barrier -- never weights competing
    inside one scalar "best failure". Each is read off the existing
    ``transfers.mirrors.EquivalenceEvidence`` semantics (``_pair_outcome``);
    this is not a second reason taxonomy."""
    MATCH = "match"
    # Pairing with this canonical is plausible, proof was actually attempted,
    # and the evidence has not resolved either way.
    PLAUSIBLE_UNRESOLVED = "plausible_unresolved"
    # This canonical is not a candidate at all (a cheap pairing rejection).
    NONPAIRING = "nonpairing"
    CONTRADICTORY = "contradictory"
    STRUCTURALLY_UNPROVABLE = "structurally_unprovable"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class CanonicalOutcome:
    """The proof outcome against ONE canonical artifact. ``past_name``: the
    pair whose evidence proved it differs in name -- the match rests on the
    name-independent proof contract, and its attachment must re-check that
    contract's one-account rule (``CanonicalOwnership.attach``)."""
    primary: object
    outcome: str
    evidence: EquivalenceEvidence
    past_name: bool = False


@dataclass(frozen=True)
class MappingResult:
    primary: object | None
    evidence: EquivalenceEvidence
    cardinality: int = 0
    outcome: str = MappingOutcome.NONPAIRING
    # Every canonical whose pairing is plausible and whose attempted proof is
    # still unresolved. Unrelated/non-pairing canonicals never appear here and
    # can never remove an entry from it.
    plausible: tuple = ()
    # The match rests on a proof past the names (``CanonicalOutcome``).
    past_name: bool = False
    # An attempted, unresolved proof against an owner whose recovery is
    # exhausted (``_mapping``): it never holds, but may be tried again.
    exhausted_unresolved: EquivalenceEvidence | None = None

    @property
    def matched(self) -> bool:
        return (
            self.outcome == MappingOutcome.MATCH
            and self.primary is not None
            and self.evidence.proves_collection_member
        )

    @property
    def unverified_target(self):
        """The one canonical artifact an exhausted hold may be associated with:
        zero proven matches and exactly one plausible unresolved target. Any
        other shape (a proven match beside it, or several plausible targets)
        names nothing -- a target is never guessed."""
        if self.outcome != MappingOutcome.PLAUSIBLE_UNRESOLVED or self.cardinality or len(self.plausible) != 1:
            return None
        return self.plausible[0]

    @property
    def must_hold(self) -> bool:
        """The writer barrier: at least one plausible canonical pairing remains
        unresolved after proof was actually attempted, so nothing else in the
        canonical set can grant permission to materialize independently."""
        return self.outcome == MappingOutcome.PLAUSIBLE_UNRESOLVED


def _normalized_candidates(record, candidates):
    """A request's candidates as core materializes them: in priority order, a
    manifest member's carrying the member's name, path and the size and
    integrity it declared (a candidate's own facts win)."""
    ordered = tuple(sorted(candidates, key=lambda candidate: -candidate.priority))
    if record.entry:
        ordered = tuple(replace(
            candidate,
            name=record.entry.name,
            relative_path=record.entry.relative_path,
            expected_bytes=candidate.expected_bytes or record.entry.expected_bytes,
            integrity=candidate.integrity or record.entry.integrity,
        ) for candidate in ordered)
    return ordered


def _with_known_size(candidate, size: int):
    if candidate.expected_bytes > 0 or size <= 0:
        return candidate
    return replace(candidate, expected_bytes=size)


def _evidence_score(evidence: EquivalenceEvidence):
    kind_rank = {
        EvidenceKind.UNAVAILABLE: 0,
        EvidenceKind.PREFIX_CONTENT_SAMPLE: 10,
        EvidenceKind.FULL_CONTENT_SAMPLE: 20,
        # Resolver-attested identity (specification section 8.3) is stronger
        # than a live content sample -- it is an authoritative fact reported
        # by the resolver itself -- but is not byte-for-byte cryptographic
        # proof, so it ranks below strong integrity verification.
        EvidenceKind.RESOLVER_ATTESTED: 25,
        EvidenceKind.STRONG_INTEGRITY: 30,
    }[evidence.kind]
    if evidence.kind != EvidenceKind.UNAVAILABLE:
        return kind_rank, 0, 0
    failure_rank = {
        EvidenceFailureClass.TRANSIENT: 4,
        EvidenceFailureClass.CONTRADICTORY: 3,
        EvidenceFailureClass.STRUCTURAL: 2,
        EvidenceFailureClass.NONE: 0,
    }.get(evidence.failure_class, 0)
    specificity = (2 if evidence.reason == NAME_INDEPENDENT_UNPROVEN
                   else int(evidence.reason not in {"", "pairing_mismatch", "no_unique_mapping"}))
    return kind_rank, failure_rank, specificity


def _better(left: EquivalenceEvidence, right: EquivalenceEvidence) -> EquivalenceEvidence:
    return right if _evidence_score(right) > _evidence_score(left) else left


def _pair_outcome(evidence: EquivalenceEvidence) -> str:
    """Classify one pairwise evidence through the existing
    ``EquivalenceEvidence`` semantics alone."""
    if evidence.proves_collection_member:
        return MappingOutcome.MATCH
    if evidence.failure_class == EvidenceFailureClass.CONTRADICTORY:
        return MappingOutcome.CONTRADICTORY
    if evidence.proof_structurally_unavailable:
        return MappingOutcome.STRUCTURALLY_UNPROVABLE
    if evidence.unresolved_pairing:
        return MappingOutcome.PLAUSIBLE_UNRESOLVED
    return MappingOutcome.NONPAIRING


def _representative(evidences) -> EquivalenceEvidence:
    """One evidence standing for a set that ALL share one outcome, chosen
    independently of iteration order. Only ever applied within a single
    outcome class -- it never decides between classes."""
    return min(evidences, key=lambda item: (
        tuple(-rank for rank in _evidence_score(item)), str(item.reason), int(item.total_bytes),
    ))


# Within ONE canonical artifact every candidate is a verified route to the same
# object, so its pairwise facts combine about that one object: any proof is a
# match; otherwise an affirmative contradiction with a verified member
# distinguishes the object; otherwise an attempted-but-unresolved proof keeps
# it plausible; otherwise a plausible pair for which no proof can exist; and
# only when every pair is a cheap pairing rejection is it not a candidate.
_CANONICAL_OUTCOME_PRECEDENCE = (
    MappingOutcome.MATCH, MappingOutcome.CONTRADICTORY, MappingOutcome.PLAUSIBLE_UNRESOLVED,
    MappingOutcome.STRUCTURALLY_UNPROVABLE, MappingOutcome.NONPAIRING,
)


async def _proof_against_primary(primary, incoming, registry, context=None, *, names_bind=True) -> CanonicalOutcome:
    """The proof outcome against one canonical artifact. ``names_bind=False``
    only for an owner the request's name need not match
    (``_name_independent_targets``).

    Traversal stops at the first evidence that already ``proves_individual``:
    that is the strongest requirement any consumer of a match has, so sampling
    the artifact's remaining candidates could not change the outcome -- after
    one pass over every source when the owner is compared past its name
    (``mirrors.integrity_veto``): a matching source never conceals another
    source's contradicting digest."""
    if not names_bind:
        veto = integrity_veto(primary.candidates, incoming, past_names=True)
        if veto is not None:
            return CanonicalOutcome(primary, _pair_outcome(veto), veto)
    by_outcome = {}
    for left in primary.candidates:
        left = _with_known_size(left, primary.expected_bytes)
        for right in incoming:
            evidence = await shared_evidence(left, right, registry, context, names_bind=names_bind)
            if evidence.proves_individual:
                # Which contract authorized THIS proof: a pair agreeing in name
                # is the established name-bound one; any other is past its name.
                past_name = not names_bind and not (logical_key(left) and logical_key(left) == logical_key(right))
                return CanonicalOutcome(primary, MappingOutcome.MATCH, evidence, past_name)
            by_outcome.setdefault(_pair_outcome(evidence), []).append(evidence)
    for outcome in _CANONICAL_OUTCOME_PRECEDENCE:
        if outcome in by_outcome:
            return CanonicalOutcome(primary, outcome, _representative(by_outcome[outcome]))
    return CanonicalOutcome(
        primary, MappingOutcome.NONPAIRING, EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason="pairing_mismatch"),
    )


def _mapping_decision(outcomes) -> MappingResult:
    """Combine per-canonical outcomes. Pure, and independent of the order in
    which the canonicals were evaluated."""
    grouped = {}
    for item in outcomes:
        grouped.setdefault(item.outcome, []).append(item)

    def evidence_of(outcome):
        return _representative([item.evidence for item in grouped[outcome]])

    matches = grouped.get(MappingOutcome.MATCH, [])
    plausible = tuple(sorted(
        (item.primary for item in grouped.get(MappingOutcome.PLAUSIBLE_UNRESOLVED, [])),
        key=lambda primary: primary.id,
    ))
    if len(matches) > 1:
        return MappingResult(
            None, EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason="ambiguous_mapping"), len(matches),
            MappingOutcome.AMBIGUOUS, plausible,
        )
    cardinality = len(matches)
    if plausible:
        # A plausible target whose attempted proof is unresolved holds the
        # writer barrier whatever the other canonicals answered: beside one
        # proven match it forbids guessing, and with none it forbids an
        # independent writer. Non-pairing canonicals are not consulted.
        return MappingResult(
            None, evidence_of(MappingOutcome.PLAUSIBLE_UNRESOLVED), cardinality,
            MappingOutcome.PLAUSIBLE_UNRESOLVED, plausible,
        )
    if matches:
        if MappingOutcome.STRUCTURALLY_UNPROVABLE in grouped:
            # Existing ambiguity protection: a second pairable canonical for
            # which no proof can exist keeps the one proven match from being
            # guessed as unique (the degraded fallback, never a HOLD).
            return MappingResult(
                None, evidence_of(MappingOutcome.STRUCTURALLY_UNPROVABLE), cardinality,
                MappingOutcome.STRUCTURALLY_UNPROVABLE,
            )
        return MappingResult(matches[0].primary, matches[0].evidence, cardinality, MappingOutcome.MATCH,
                             past_name=matches[0].past_name)
    for outcome in (MappingOutcome.CONTRADICTORY, MappingOutcome.STRUCTURALLY_UNPROVABLE, MappingOutcome.NONPAIRING):
        if outcome in grouped:
            return MappingResult(None, evidence_of(outcome), 0, outcome)
    fallback = EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason="no_unique_mapping")
    return MappingResult(None, fallback, 0, _pair_outcome(fallback))


async def _mapping(canonicals, incoming, registry, context=None, unbound=frozenset()) -> MappingResult:
    """Require one and only one canonical target; never guess around unproven peers.
    ``unbound``: the ids of the owners whose names need not match.

    An owner whose recovery is exhausted (state ``error``,
    ``CanonicalOwnership.equivalence_targets``) has no writer to protect. It is
    asked only once every other owner is ruled out, and only its affirmative
    answer counts: the one proven match, or a proven distinction. Short of
    that it decides nothing and holds nobody; an attempted proof that stayed
    unresolved is reported in ``exhausted_unresolved``."""
    async def decide(owners):
        return _mapping_decision([
            await _proof_against_primary(primary, incoming, registry, context, names_bind=primary.id not in unbound)
            for primary in owners
        ])

    exhausted = tuple(item for item in canonicals if item.state == "error")
    others = tuple(item for item in canonicals if item.state != "error")
    mapping = await decide(others)
    if not exhausted or (others and mapping.outcome not in {
            MappingOutcome.NONPAIRING, MappingOutcome.CONTRADICTORY}):
        return mapping
    stopped = await decide(exhausted)
    if stopped.matched or (stopped.outcome == MappingOutcome.CONTRADICTORY
                           and mapping.outcome != MappingOutcome.CONTRADICTORY):
        return stopped
    return replace(mapping, exhausted_unresolved=stopped.evidence) if stopped.must_hold else mapping


async def _name_independent_targets(engine, record, incoming, canonicals) -> frozenset:
    """The owners a standalone request may be proven equal to whatever the
    names: a standalone sole material owner of ANOTHER transfer within the
    request's principal scope (``CanonicalOwnership.name_independent_owner``).
    Within one transfer, and for every collection member, names stay bound --
    each named deliverable the submission asked for is its own."""
    if not canonicals or not await _standalone_request(engine, record, incoming):
        return frozenset()
    eligible = []
    for primary in sorted(canonicals, key=lambda item: item.id):
        if len(eligible) >= COMPLETED_REUSE_LIMIT:
            # Bounded: at most this many owners are compared past their
            # names in one decision (oldest first); the rest stay name-bound.
            break
        if (int(primary.transfer_id) != int(record.transfer_id)
                and await engine.canonical.name_independent_owner(record, primary)):
            eligible.append(primary.id)
    return frozenset(eligible)


async def _durable_mapping(engine, request_id: str) -> int | None:
    """DP 1.0.12 Section 6: durable canonical membership for ``request_id``,
    discoverable for both cross-transfer and same-transfer contributors via
    ``transfers.canonical.CanonicalOwnership.durable_owner_for_request`` (the
    canonical-owner/repository owner of this lookup -- never ad hoc SQL
    duplicated at this layer)."""
    return await engine.canonical.durable_owner_for_request(request_id)


def _decision(record, incoming, decision: str, reason: str = "", *, evidence=None,
              mapping_cardinality: int = 0, retry_count: int = 0) -> None:
    """Record sanitized cohort disposition without endpoint/source secrets."""
    candidate = incoming[0] if incoming else None
    logger.debug(
        "cross-transfer collection request=%s artifact=%r declared_size=%d decision=%s reason=%s "
        "evidence=%s failure_class=%s mapping_cardinality=%d retry=%d/%d",
        record.id,
        logical_key(candidate) if candidate is not None else "",
        max(0, int(candidate.expected_bytes or 0)) if candidate is not None else 0,
        decision,
        reason or "none",
        evidence.kind if evidence is not None else "none",
        evidence.failure_class if evidence is not None else "none",
        int(mapping_cardinality), int(retry_count), _PROOF_RETRY_BUDGET,
    )


def _reconsideration_delay(retries: int) -> float:
    """Delay before the next reconsideration of a temporarily unproven hold,
    after ``retries`` automatic proof attempts (budget included)."""
    return min(_RECONSIDER_CAP_SECONDS,
               _RECONSIDER_BASE_SECONDS * 2 ** max(0, int(retries) - _PROOF_RETRY_BUDGET))


def _temporarily_unproven(reason: str) -> bool:
    """A held proof whose failure was transient (``EvidenceFailureClass``)."""
    return EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason=str(reason or "")).failure_class \
        == EvidenceFailureClass.TRANSIENT


async def _reconsideration_due(engine, request_id: str) -> bool:
    """A temporarily unproven hold whose scheduled reconsideration is due."""
    async with get_db() as db:
        row = await db.fetchone(
            "SELECT state,retry_at,equivalence_reason FROM transfer_requests WHERE id=?", (request_id,))
    return bool(row) and row["state"] == "materializing" and 0 < float(row["retry_at"] or 0) <= float(
        engine.clock()) and _temporarily_unproven(row["equivalence_reason"])


def _retry_delay(engine) -> float:
    configured = float(getattr(engine.policy, "retry_delay", 1.0) or 0.0)
    return min(_PROOF_RETRY_DELAY_CAP, max(0.1, configured))


async def _disposition(request_id: str) -> str:
    async with get_db() as db:
        row = await db.fetchone(
            "SELECT equivalence_disposition FROM transfer_requests WHERE id=?",
            (request_id,),
        )
    return str(row.get("equivalence_disposition") or "") if row else ""


def _held_disposition(target) -> tuple[str, int | None]:
    """The durable (disposition, target) pair for a hold whose automatic proof
    acquisition has stopped."""
    if target is None:
        return "exhausted", None
    return _UNVERIFIED_DISPOSITION, int(target.id)


async def _proof_disposition(request_id: str, disposition: str, reason: str, *,
                             clear_retry=False, preserve_reason=False, target_artifact_id: int | None = None) -> None:
    """The one disposition writer. The associated target is written with every
    disposition, so it exists only beside ``unverified`` and any transition
    away from it clears it in the same statement."""
    async with get_db() as db:
        await db.execute(
            """UPDATE transfer_requests SET
                equivalence_reason=CASE
                    WHEN ? AND COALESCE(equivalence_reason,'')!='' THEN equivalence_reason
                    ELSE ? END,
                equivalence_disposition=?,equivalence_target_artifact_id=?,
                retry_at=CASE WHEN ? THEN 0 ELSE retry_at END
                WHERE id=?""",
            (int(preserve_reason), str(reason or ""), disposition,
             target_artifact_id if disposition == _UNVERIFIED_DISPOSITION else None, int(clear_retry), request_id),
        )
        await db.commit()


async def reopen_unverified_associations(transfer_id: int) -> int:
    """Clear the terminal UNVERIFIED equivalence state of ``transfer_id``'s
    own requests so ordinary proof may run again; returns how many were
    reopened.

    The equivalence owner reopening its OWN durable state -- never a second
    reconsideration service, and never a membership mutation: a reopened
    request has no binding, origin or consolidation row to undo (an
    UNVERIFIED association never created any), so this only restores the
    request to the pre-decision state the ordinary
    ``coordinate_collection`` path already knows how to evaluate. The
    bounded retry budget is reset because this is an explicit operator
    reconsideration, exactly the wake source Section 4.3 always named; no
    scheduler tick can reach this function, so it can never become automatic
    reconsideration.

    Deliberately narrow: only ``unverified`` rows still in MATERIALIZING are
    touched, so a request that has since become a verified member, been
    proven distinct, or failed is left alone.
    """
    async with get_db() as db:
        cursor = await db.execute(
            """UPDATE transfer_requests SET equivalence_disposition='',equivalence_reason=NULL,
                equivalence_target_artifact_id=NULL,equivalence_retry_count=0,retry_at=0
                WHERE transfer_id=? AND state='materializing' AND equivalence_disposition=?""",
            (int(transfer_id), _UNVERIFIED_DISPOSITION),
        )
        await db.commit()
    return int(cursor.rowcount or 0)


async def _invalidate_stale_target(request_id: str, target_artifact_id: int) -> bool:
    """Clear ONE stale UNVERIFIED association: ``request_id`` held against
    exactly ``target_artifact_id``, which will never deliver -- it terminally
    failed or its operator withdrew it (``target_gone_sql``). True only when
    this call cleared it.

    Compare-and-set on the exact old pair: a request that has left
    MATERIALIZING, carries any newer disposition, or is now associated with a
    different target is never touched, and neither is one whose target has
    not failed. The bounded proof state belonged to the stale association and
    is reset with it. This is not identity evidence: the cleared request is
    exactly the pre-decision state ordinary ``coordinate_collection`` already
    evaluates -- never independent/released, never a membership mutation."""
    async with get_db() as db:
        cursor = await db.execute(
            f"""UPDATE transfer_requests SET equivalence_disposition='',equivalence_reason=NULL,
                equivalence_target_artifact_id=NULL,equivalence_retry_count=0,retry_at=0
                WHERE id=? AND state='materializing' AND equivalence_disposition=?
                AND equivalence_target_artifact_id=?
                AND EXISTS(SELECT 1 FROM download_files c WHERE c.id=? AND {target_gone_sql("c")})""",
            (request_id, _UNVERIFIED_DISPOSITION, int(target_artifact_id), int(target_artifact_id)),
        )
        await db.commit()
    return bool(cursor.rowcount)


def unverified_association_sql(alias: str = "") -> str:
    """The one predicate of an UNVERIFIED association still owed proof, over
    ``transfer_requests`` columns (``alias``-qualified): what an operator
    reconsideration reopens, and what every projection of it reads."""
    column = f"{alias}." if alias else ""
    return f"{column}state='materializing' AND {column}equivalence_disposition='{_UNVERIFIED_DISPOSITION}'"


def scheduled_proof_sql(alias: str = "") -> str:
    """An UNVERIFIED association still owed proof (``unverified_association_sql``)
    whose next proof attempt is scheduled (``retry_at`` set): proof work the
    equivalence owner will still do, not a terminal outcome."""
    column = f"{alias}." if alias else ""
    return f"{unverified_association_sql(alias)} AND COALESCE({column}retry_at,0)>0"


# Requests whose association may have been cleared before clearings were
# recorded (``db.database.ASSOCIATION_ENDED_TRIGGER``, 1.0.19), where nothing
# says onto which file of another it was: no target, no consolidation, no file
# of its own, no proof that its source is distinct. Either their transfer was
# settled as consolidated by then, or it was there by then and, live, never was:
# there it is a request that got as far as having its identity decided, whatever
# became of it since: a route of its once answered with candidates. The route
# keeps those (``candidate_summary``, written with that answer and never after
# it); its ``outcome`` and its attempt's ``state`` are what a Retry or another
# route makes of them, and are not asked. ``:began``: the moment the recording began.
_LOST_ASSOCIATIONS_SQL = f"""
    SELECT r.id, r.transfer_id, r.payload, r.metadata, t.status FROM transfer_requests r
        JOIN torrents t ON t.id=r.transfer_id
        WHERE r.id IN (
            SELECT s.id FROM transfer_requests s WHERE s.transfer_id IN (SELECT e.transfer_id FROM application_events e
                WHERE e.kind='consolidated' AND COALESCE(e.created_at,'')<=:began)
            UNION
            SELECT l.id FROM transfer_requests l JOIN torrents lt ON lt.id=l.transfer_id
                WHERE l.state IN ('materializing','failed','pending','resolving','waiting','waiting_parent','input_required')
                AND COALESCE(lt.created_at,'')<=:began
                AND (l.state='materializing' OR EXISTS (SELECT 1 FROM route_attempt_provenance p
                    WHERE p.request_id=l.id AND p.candidate_summary NOT IN ('','[]'))))
        AND r.equivalence_target_artifact_id IS NULL AND r.state!='skipped'
        AND COALESCE(r.equivalence_disposition,'') NOT IN
            ({",".join(f"'{item}'" for item in sorted(_PROVEN_DISTINCT_DISPOSITIONS))})
        AND NOT EXISTS (SELECT 1 FROM transfer_requests c WHERE c.parent_id=r.id)
        AND NOT EXISTS (SELECT 1 FROM artifact_consolidations ac WHERE ac.source_request_id=r.id)
        AND NOT EXISTS (SELECT 1 FROM download_files f WHERE f.request_id=r.id)"""


def _stored_names(value, *path) -> set[str]:
    """The logical keys of what a stored request, entry or candidate list
    names; unreadable, none."""
    try:
        data = json.loads(value) if value else None
        for step in path:
            data = data.get(step) if isinstance(data, dict) else None
    except (TypeError, ValueError):
        return set()
    return {key for item in (data if isinstance(data, list) else [data]) if isinstance(item, dict)
            for key in [logical_key(SimpleNamespace(relative_path=item.get("relative_path"), name=item.get("name")))]
            if key}


async def _request_names(db, requests: dict[str, tuple]) -> dict[str, set[str]]:
    """Each request's logical keys (``payload``, ``metadata``): its manifest
    entry's, which name it wherever it is one; else its own and those of every
    candidate it ever resolved to, whatever became of that attempt."""
    names = {request: _stored_names(entry) or _stored_names(payload) for request, (payload, entry) in requests.items()}
    resolved = [request for request, (_payload, entry) in requests.items() if not _stored_names(entry)]
    for at in range(0, len(resolved), 500):
        part = resolved[at:at + 500]
        for row in await db.fetchall(
                f"""SELECT request_id,result FROM resolution_attempts WHERE result IS NOT NULL
                    AND request_id IN ({",".join("?" * len(part))})""", part):
            names[row["request_id"]] |= _stored_names(row["result"], "candidates")
    return names


async def lost_contributors(db, transfer_ids) -> dict[int, dict[int, dict[int, str]]]:
    """Which other transfers may have been settled onto each file of
    ``transfer_ids`` without a record of it that survived (AUDIT-1.0.20 R1-D3):
    ``{transfer: {file: {other transfer: its status}}}``.

    Before 1.0.19 a cleared association left no trace of its file. What is left
    is a request that may have been settled onto SOME file, and a file it can
    have been settled onto carries its logical name: that was asked of every association
    but those past a name, which are one account's own (``transfers.canonical
    ._principal_scope_sql``). So a file is matched by name and by nothing less. It is a reason
    not to destroy the file, never an association: nothing is written, nobody
    is shown it, and no proof, settlement or Retry reads it."""
    found: dict[int, dict[int, dict[int, str]]] = {}
    ledger = await db.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
    began = await db.fetchone("SELECT applied_at FROM schema_migrations WHERE version=?",
                              (LOOKUP_INDEX_STEP,)) if ledger else None
    # Not known when it began: all of it may be older ('~' sorts after any date).
    lost = await db.fetchall(_LOST_ASSOCIATIONS_SQL, {"began": str(began["applied_at"]) if began else "~"})
    ids = [int(item) for item in transfer_ids]
    if not lost or not ids:
        return found
    by_name: dict[str, dict[int, str]] = {}
    names = await _request_names(db, {row["id"]: (row["payload"], row["metadata"]) for row in lost})
    for row in lost:
        for name in names[row["id"]]:
            by_name.setdefault(name, {})[int(row["transfer_id"])] = str(row["status"])
    files = await db.fetchall(
        f"""SELECT f.id,f.torrent_id,f.request_id,f.candidates,r.payload,r.metadata,
                CASE WHEN f.mirror_state='standby' THEN f.mirror_group_id END AS merged_into
            FROM download_files f LEFT JOIN transfer_requests r ON r.id=f.request_id
            WHERE f.torrent_id IN ({",".join("?" * len(ids))})""", ids)
    own = await _request_names(db, {row["request_id"]: (row["payload"], row["metadata"])
                                    for row in files if row["request_id"]})
    for row in files:
        transfer = int(row["torrent_id"])
        for name in _stored_names(row["candidates"]) | own.get(row["request_id"], set()):
            others = {other: status for other, status in by_name.get(name, {}).items() if other != transfer}
            for file in {int(row["id"]), int(row["merged_into"] or row["id"])} if others else ():
                found.setdefault(transfer, {}).setdefault(file, {}).update(others)
    return found


async def unverified_association_count(transfer_id: int) -> int:
    """How many of ``transfer_id``'s requests are terminal UNVERIFIED
    associations -- the one fact an operator-reconsideration trigger needs to
    decide whether there is anything to reconsider at all."""
    async with get_db() as db:
        row = await db.fetchone(
            f"SELECT COUNT(*) AS n FROM transfer_requests WHERE transfer_id=? AND {unverified_association_sql()}",
            (int(transfer_id),),
        )
    return int((row or {}).get("n") or 0)


async def _schedule_proof_retry(engine, record, incoming, evidence, *, mapping_cardinality: int,
                                exhaustion_disposition: str = "exhausted",
                                exhaustion_target_artifact_id: int | None = None) -> bool:
    """Persist one bounded future proof opportunity; False means budget exhausted.

    ``exhaustion_disposition`` (with its ``unverified`` target, if any) is what
    an exhausted budget durably becomes, written in the same transaction that
    observes the exhaustion. Only the bootstrap barrier passes ``provisional``
    and only a single-plausible-target hold passes ``unverified``, so a crash
    can never strand an admitted request in a held state."""
    now = float(engine.clock())
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await db.fetchone(
            """SELECT state,equivalence_retry_count,retry_at,equivalence_disposition
                FROM transfer_requests WHERE id=?""",
            (record.id,),
        )
        if not row or row["state"] != "materializing":
            await db.commit()
            return True
        retries = int(row.get("equivalence_retry_count") or 0)
        scheduled_at = float(row.get("retry_at") or 0)
        if row.get("equivalence_disposition") == "pending" and scheduled_at > now:
            await db.commit()
            _decision(record, incoming, "proof_retry_already_pending", evidence.reason,
                      evidence=evidence, mapping_cardinality=mapping_cardinality, retry_count=retries)
            return True
        if evidence.reason == REMOTE_CAPACITY_REASON:
            # The source server refused to admit the proof (its own connection
            # limit): nothing was proven or disproven, so no budget is spent --
            # the proof simply waits for capacity, never becoming a held state
            # (nor losing one it already is).
            # Siblings refused together must not retry together (they would
            # only collide again): each waits its own stable share of one to
            # four retry delays.
            share = int(hashlib.sha256(str(record.id).encode("utf-8")).hexdigest()[:8], 16) % 3000
            retry_at = now + _retry_delay(engine) * (1 + share / 1000)
            if row.get("equivalence_disposition") == _UNVERIFIED_DISPOSITION:
                # A due reconsideration was refused. The association stands as
                # it was -- its contributor may have settled on it, and only it
                # brings the request back (``CanonicalOwnership.reconsidering``)
                # -- and is asked again at its own unspent, unchanged cadence.
                await db.execute(
                    "UPDATE transfer_requests SET equivalence_reason=?,retry_at=? WHERE id=? AND state='materializing'",
                    (evidence.reason, retry_at + _reconsideration_delay(retries), record.id),
                )
            else:
                await db.execute(
                    """UPDATE transfer_requests SET equivalence_reason=?,equivalence_disposition='pending',
                        equivalence_target_artifact_id=NULL,retry_at=? WHERE id=? AND state='materializing'""",
                    (evidence.reason, retry_at, record.id),
                )
            await db.commit()
            _decision(record, incoming, "remote_capacity_wait", evidence.reason,
                      evidence=evidence, mapping_cardinality=mapping_cardinality, retry_count=retries)
            return True
        if retries >= _PROOF_RETRY_BUDGET:
            # The short budget is spent. A transient failure only leaves the
            # identity TEMPORARILY unproven: the same hold is written, plus
            # its next low-frequency reconsideration. Anything else stays the
            # terminal, fail-closed hold it always was.
            reconsider = (exhaustion_disposition in _HELD_DISPOSITIONS
                          and evidence.failure_class == EvidenceFailureClass.TRANSIENT)
            # A hold that was already there is the outcome of a performed
            # reconsideration: it counts, so the next one waits longer.
            if reconsider and row.get("equivalence_disposition") in _HELD_DISPOSITIONS:
                retries += 1
            reconsider = reconsider and retries < _PROOF_RETRY_BUDGET + _RECONSIDER_LIMIT
            await db.execute(
                """UPDATE transfer_requests SET equivalence_reason=?,equivalence_disposition=?,
                    equivalence_target_artifact_id=?,equivalence_retry_count=?,retry_at=? WHERE id=?""",
                (evidence.reason or "sampler_unavailable", exhaustion_disposition,
                 exhaustion_target_artifact_id if exhaustion_disposition == _UNVERIFIED_DISPOSITION else None,
                 retries, now + _reconsideration_delay(retries) if reconsider else 0, record.id),
            )
            await db.commit()
            _decision(record, incoming, "proof_reconsideration_scheduled" if reconsider else "proof_retry_exhausted",
                      evidence.reason or "sampler_unavailable",
                      evidence=evidence, mapping_cardinality=mapping_cardinality, retry_count=retries)
            return False
        retries += 1
        retry_at = now + _retry_delay(engine)
        await db.execute(
            """UPDATE transfer_requests SET equivalence_retry_count=?,equivalence_reason=?,
                equivalence_disposition='pending',equivalence_target_artifact_id=NULL,retry_at=?
                WHERE id=? AND state='materializing'""",
            (retries, evidence.reason or "sampler_unavailable", retry_at, record.id),
        )
        await db.commit()
    _decision(record, incoming, "pending_proof_retry", evidence.reason,
              evidence=evidence, mapping_cardinality=mapping_cardinality, retry_count=retries)
    return True


def _must_hold(mapping: MappingResult) -> bool:
    """Unresolved evidence from a proof that was actually attempted never
    authorizes an independent writer, whether or not it is retryable, and
    whatever any OTHER canonical answered: the decision reads the mapping's own
    ``PLAUSIBLE_UNRESOLVED`` state, never one evidence that happened to win a
    reduction. The one exception is structural absence of any possible proof
    (``STRUCTURALLY_UNPROVABLE`` / ``AMBIGUOUS``: no sampling capability, or no
    unique mapping): it says nothing about the material, and independence is
    then authorized by the existing structurally-unprovable degraded fallback
    (``_bootstrap_admission`` and the steady-state precedent below) -- never
    inferred from ``retryable`` or ``unresolved_pairing``."""
    return mapping.must_hold


def _released_disposition(mapping: MappingResult) -> str:
    """The durable disposition of a mapping that does NOT hold the barrier."""
    return "contradictory" if mapping.outcome == MappingOutcome.CONTRADICTORY else "independent"


async def _hold_unresolved(engine, record, incoming, evidence, *, mapping_cardinality: int, target=None) -> bool:
    """Consume unresolved-pairing evidence without ever releasing independence.

    Retryability decides only whether another automatic proof attempt is
    scheduled; it never decides whether unresolved identity becomes
    independence. True means a bounded proof retry is scheduled. False means
    automatic proof acquisition has stopped -- the retry budget is spent
    (``_schedule_proof_retry`` persisted it) or the evidence is not retryable
    at all -- and ``record`` is durably held with its timer cleared:
    ``unverified`` when ``target`` names the one plausible canonical artifact
    that proof was attempted against (``MappingResult.unverified_target`` of
    ``record``'s OWN mapping), otherwise ``exhausted``. The writer barrier
    stays up either way; when the hold became ``unverified`` the canonical
    settlement owner is asked whether the parent now has any writer-capable
    work left."""
    disposition, target_artifact_id = _held_disposition(target)
    if evidence.retryable:
        if await _schedule_proof_retry(
            engine, record, incoming, evidence, mapping_cardinality=mapping_cardinality,
            exhaustion_disposition=disposition, exhaustion_target_artifact_id=target_artifact_id,
        ):
            return True
    else:
        await _proof_disposition(
            record.id, disposition, evidence.reason or "sampler_unavailable", clear_retry=True,
            target_artifact_id=target_artifact_id,
        )
        _decision(record, incoming, "hold_non_retryable", evidence.reason or "sampler_unavailable",
                  evidence=evidence, mapping_cardinality=mapping_cardinality)
    if disposition == _UNVERIFIED_DISPOSITION:
        await engine.canonical.settle(record.transfer_id)
    return False


async def decision_acquires_proof(engine, record) -> bool:
    """Whether ``record``'s next materialization decision acquires any proof
    at all: it is still deciding (MATERIALIZING) and its durable disposition
    is undecided, or it is held and its reconsideration is due (or its
    association's target failed, which reopens the question). Read-only --
    the same quiescence ``coordinate_collection`` enforces, asked by the
    authentication boundary before it acquires anything outside the cohort
    lock, so a quiescent hold is never sampled."""
    async with get_db() as db:
        row = await db.fetchone("SELECT state,equivalence_disposition FROM transfer_requests WHERE id=?",
                                (record.id,))
    if not row or row["state"] != "materializing":
        return False
    disposition = str(row["equivalence_disposition"] or "")
    if (disposition in _INDEPENDENT_DISPOSITIONS
            or disposition in {_PROVISIONAL_DISPOSITION, "bootstrap_unprovable"}):
        return False
    if disposition in _HELD_DISPOSITIONS:
        return await _reconsideration_due(engine, record.id) or (
            disposition == _UNVERIFIED_DISPOSITION
            and await engine.repository.failed_unverified_target(record.id) is not None)
    return True


async def own_routes_to_prove(engine, record, candidates) -> tuple:
    """The deciding request's OWN routes whose evidence its next decision
    acquires from current canonical truth -- read-only and I/O-free, so the
    materialization owner can acquire exactly these (and nothing the decision
    would not sample) before the cohort lock:

    * against canonical targets (the associated one of a due UNVERIFIED
      reconsideration, otherwise every equivalence target): each own route
      some target route needs sampled content to be proven against
      (``mirrors.requires_sampling`` -- a pairing rejection, integrity or
      resolver attestation needs none);
    * with no target yet: each own route a same-transfer material sibling
      could compete with (the bootstrap barrier's self-proof), unless the
      collection owner holds the request or its self-proof is structurally
      impossible."""
    if not await decision_acquires_proof(engine, record):
        return ()
    incoming = _normalized_candidates(record, candidates)
    disposition = await _disposition(record.id)
    associated = (await _association_target(engine, record))[1] if disposition == _UNVERIFIED_DISPOSITION else None
    targets = (associated,) if associated is not None else await engine.canonical.equivalence_targets(record)
    against = tuple(route for route in incoming if any(
        requires_sampling(_with_known_size(left, target.expected_bytes), route)
        for target in targets for left in target.candidates))
    if any(target.state != "error" for target in targets):
        return against
    # Exhausted owners alone leave the bootstrap barrier's self-proof due too.
    if disposition == "bootstrap_unprovable" or await engine.canonical.collection_owner(record.transfer_id) is not None:
        return against
    records = await engine.repository.requests(record.transfer_id)
    keys = set()
    for sibling in _same_transfer_material_cohort(records, record):
        if sibling.id == record.id:
            continue
        routes = await engine.repository.resolved_candidates(sibling.id)
        keys |= {logical_key(item) for item in routes} if routes else {_prospective_logical_key(sibling)}
    return tuple(route for route in incoming
                 if route in against or any(_could_compete(key, logical_key(route)) for key in keys))


async def _association_target(engine, record):
    """``(target id, artifact)`` of the canonical artifact ``record`` is
    associated with as an UNVERIFIED contribution; the artifact is ``None``
    once it is no longer a valid equivalence target."""
    async with get_db() as db:
        row = await db.fetchone("SELECT equivalence_target_artifact_id FROM transfer_requests WHERE id=?",
                                (record.id,))
    target_id = row["equivalence_target_artifact_id"] if row else None
    if target_id is None:
        return None, None
    return int(target_id), next((item for item in await engine.canonical.equivalence_targets(record)
                                 if item.id == int(target_id)), None)


async def reconsider_association(engine, record, incoming, context) -> bool:
    """ONE due reconsideration of an UNVERIFIED association: a proof of
    ``record``'s own routes against exactly the canonical artifact it is
    associated with -- never against a guessed other target, never a cohort
    walk. The one path, whether the contributor is still live or has settled
    CONSOLIDATED (``CanonicalOwnership.reconsidering``).

    * proven (individual proof): promoted -- attached as a verified,
      executable route of that artifact, disposition ``recovered``;
    * affirmatively contradicted: detached -- ``contradictory`` with no target;
      a settled contributor is reopened (``CanonicalOwnership.reopen``), since
      it now owes independent work, and a live one may allocate (False);
    * anything else (still transient, a weak match, input that cannot be
      asked, no proof possible): the association stands, fail-closed, with
      its next bounded reconsideration or none (``_hold_unresolved``).

    Nothing here ever authorizes a writer from the association itself."""
    target_id, primary = await _association_target(engine, record)
    settled = not await engine._live(record.transfer_id)
    if primary is None:
        # The target stopped being a valid equivalence target without failing
        # (its object was delivered): nothing is left to prove against.
        await _proof_disposition(record.id, _UNVERIFIED_DISPOSITION, "", clear_retry=True, preserve_reason=True,
                                 target_artifact_id=target_id)
        return True
    outcome = await _proof_against_primary(primary, incoming, engine.registry, context)
    evidence = outcome.evidence
    if outcome.outcome == MappingOutcome.MATCH and evidence.proves_individual:
        if await engine.canonical.attach(primary, record, incoming, evidence.total_bytes):
            await _proof_disposition(record.id, "recovered", evidence.kind, clear_retry=True, preserve_reason=True)
            _decision(record, incoming, "association_verified", evidence.kind, evidence=evidence,
                      mapping_cardinality=1)
        return True
    if outcome.outcome == MappingOutcome.CONTRADICTORY:
        await _proof_disposition(record.id, "contradictory", evidence.reason, clear_retry=True)
        _decision(record, incoming, "association_contradicted", evidence.reason, evidence=evidence)
        if settled:
            await engine.canonical.reopen(record.transfer_id)
            return True
        return False
    if not settled and outcome.outcome != MappingOutcome.MATCH and await _await_evidence_input(
            engine, record, incoming, context):
        return True
    await _hold_unresolved(engine, record, incoming, evidence, mapping_cardinality=0, target=primary)
    return True


async def _release_cohort(records, reason: str) -> None:
    """Release proof timers without erasing a more specific stored reason."""
    if not records:
        return
    async with get_db() as db:
        for item in records:
            await db.execute(
                """UPDATE transfer_requests SET retry_at=0,
                    equivalence_disposition=CASE
                        WHEN equivalence_disposition IN ('recovered','exhausted','unverified','contradictory','independent','provisional')
                            THEN equivalence_disposition
                        ELSE 'released' END,
                    equivalence_reason=CASE
                        WHEN COALESCE(equivalence_reason,'')='' THEN ?
                        ELSE equivalence_reason END
                    WHERE id=?""",
                (reason, item.id),
            )
        await db.commit()


def _same_transfer_material_cohort(records, record):
    """Reconstruct the leaf same-transfer cohort ``record`` belongs to from
    durable request records alone -- never from arrival/scheduling order."""
    child_parents = {item.parent_id for item in records if item.parent_id is not None}
    leaves = tuple(item for item in records if item.id not in child_parents)
    if record.parent_id is not None:
        cohort = tuple(item for item in leaves if item.parent_id == record.parent_id)
    else:
        cohort = tuple(item for item in leaves if item.parent_id is None)
    return tuple(item for item in cohort if item.state != "skipped")


async def _bootstrap_self_evidence(incoming, registry, context=None) -> EquivalenceEvidence:
    """Best self-evidence across ``incoming``'s own candidate routes, acquired
    through ``transfers.mirrors.self_evidence`` -- the sole evidence-owner
    module, never a parallel sampler classifier maintained here. Any one
    affirmatively reachable route is sufficient to seed. ``incoming`` is
    already guaranteed non-empty by the caller, so ``best`` always ends up a
    real per-candidate result -- never a synthetic placeholder competing
    (and potentially winning) via ``_better``'s scoring."""
    best = None
    for candidate in incoming:
        evidence = await self_evidence(candidate, registry, context)
        if evidence.kind != EvidenceKind.UNAVAILABLE:
            return evidence
        best = evidence if best is None else _better(best, evidence)
    return best


# Dispositions under which a same-transfer sibling could still independently
# go on to produce a viable bootstrap seed: never yet evaluated ("") or
# actively retrying transient self-evidence ("pending"). Anything else --
# durably exhausted, already structurally unprovable itself, already
# independent/contradictory/released, or a terminal non-materializing state
# -- can never spontaneously recover without an explicit, external action, so
# waiting on it would deadlock (Case E) rather than merely delay.
_BOOTSTRAP_STILL_CAPABLE_DISPOSITIONS = frozenset({"", "pending"})


def _prospective_logical_key(record) -> str:
    """Best-effort logical key for a same-transfer sibling that has not
    necessarily resolved yet, from whichever name/path is already known
    pre-resolution -- the identical normalization ``mirrors.logical_key``
    applies to a resolved candidate, just over the request's own declared
    name when no candidate exists yet. Returns "" when no name is declared
    at all -- an UNKNOWN identity, never itself evidence of a mismatch."""
    if record.entry is not None:
        return logical_key(record.entry)
    return logical_key(SimpleNamespace(relative_path="", name=str(getattr(record.request, "name", "") or "")))


def _could_compete(candidate_key: str, record_key: str) -> bool:
    """A known key that differs from ``record_key`` proves this candidate
    could never have shared identity with it (Case G). An UNKNOWN key (no
    name declared/resolved yet) proves nothing either way -- it is not
    evidence of a mismatch, so it must default to "could still compete",
    never to "definitely unrelated"."""
    return not candidate_key or candidate_key == record_key


async def _bootstrap_sibling_capable(engine, record_key: str, sibling) -> bool:
    """True while ``sibling`` could still independently produce a viable
    bootstrap seed that would actually compete with ``record_key``'s own
    identity -- used only to decide whether a structurally self-evidence-
    incapable candidate must keep waiting (Case D: never win seed authority
    merely by arriving first while a capable sibling hasn't had its turn) or
    has reached the genuinely last-resort degraded case where no comparative
    evidence can ever exist for THIS candidate's identity.

    A same-transfer sibling whose logical identity is ALREADY KNOWN to
    differ from ``record_key`` (Case G: genuinely distinct multi-file
    members sharing nothing but a transfer id, e.g. two unrelated archive
    entries) was never a competitor for this seed decision -- it must not
    block this candidate's bootstrap turn merely for existing in the same
    transfer. An unresolved sibling with no declared name yet has an
    UNKNOWN identity, not a known-different one, and must still count as a
    potential competitor until its own name/candidate is known.
    """
    if sibling.state in _PENDING_STATES:
        return _could_compete(_prospective_logical_key(sibling), record_key)
    if sibling.state != "materializing":
        return False
    disposition = await _disposition(sibling.id)
    if disposition not in _BOOTSTRAP_STILL_CAPABLE_DISPOSITIONS:
        return False
    sibling_candidates = _normalized_candidates(sibling, await engine.repository.resolved_candidates(sibling.id))
    if not sibling_candidates:
        return _could_compete(_prospective_logical_key(sibling), record_key)
    return any(_could_compete(logical_key(candidate), record_key) for candidate in sibling_candidates)


async def _bootstrap_capable_siblings(engine, record, material, record_key: str):
    return [
        sibling for sibling in material
        if sibling.id != record.id and await _bootstrap_sibling_capable(engine, record_key, sibling)
    ]


async def _may_admit_provisional_writer(engine, record, incoming, evidence, material, record_key: str) -> bool:
    """Whether bounded self-proof exhaustion may admit ``record`` as the
    cohort's one provisional writer: the evidence must be in the explicit
    eligible class, at least one of the record's own candidates must be
    execution-capable, and no competing sibling may already hold the
    provisional writer role. Called only from the no-canonical bootstrap
    barrier, under the per-transfer cohort lock, so the durable sibling check
    cannot race another admission."""
    if not evidence.eligible_for_provisional_writer_after_exhaustion:
        return False
    if not any(engine.registry.claimants(ExecutionSubject.of(candidate)) for candidate in incoming):
        return False
    for sibling in material:
        if sibling.id == record.id or await _disposition(sibling.id) != _PROVISIONAL_DISPOSITION:
            continue
        sibling_candidates = _normalized_candidates(sibling, await engine.repository.resolved_candidates(sibling.id))
        if not sibling_candidates:
            if _could_compete(_prospective_logical_key(sibling), record_key):
                return False
        elif any(_could_compete(logical_key(candidate), record_key) for candidate in sibling_candidates):
            return False
    return True


async def _await_evidence_input(engine, record, incoming, context) -> bool:
    """Route THIS request's own evidence-acquisition requirement to the one
    INPUT_REQUIRED lifecycle and keep the writer barrier up while it waits.

    Only the request's own candidates may ever ask the operator: a peer's
    requirement names a candidate this request does not own and a server
    identity it did not submit, so it stays an ordinary unresolved hold. True
    means the request is durably waiting on input (no disposition is written:
    the decision itself is still open)."""
    found = context.requirement_for(incoming) if context is not None else None
    if found is None:
        return False
    candidate, integration_id, requirement = found
    await engine._evidence_input_required(record, candidate, integration_id, requirement)
    _decision(record, incoming, "hold_evidence_input", requirement.reason.value)
    return True


async def _bootstrap_admission(engine, record, incoming, disposition: str, context=None) -> bool:
    """DP 1.0.12 CANON-001 follow-up bootstrap barrier.

    Gates physical-writer admission for the FIRST request of a same-transfer
    cohort to reach ``_materialize()`` while no canonical artifact exists yet
    anywhere in the cohort. An empty canonical set is not itself
    authorization to materialize once this is genuinely a multi-member
    cohort (Canonical Ownership Invariants) -- but requiring every sibling to
    resolve before ANY of them may seed would deadlock the cohort forever, so
    the barrier is evidence-based, not sibling-count-based: ``record``'s own
    candidate(s) must clear the identical sampler/executor proof seam every
    later pairwise comparison already uses before being trusted to seed --
    exactly the check production transfer 266's DNS-failing source never
    received.

    Because every ``_materialize()`` call for one transfer is already
    serialized under the existing per-transfer cohort lock
    (``_engine_recovery.TransferEngine._materialize``), at most one request
    is ever deciding this at a time: whichever sibling's own turn under the
    lock first produces affirmative self-evidence seeds the cohort's first
    canonical artifact, regardless of ordinal -- every other sibling's own
    later turn simply observes a non-empty canonical set and proceeds
    through the existing, unchanged mapping/attach flow above. No ordinal
    comparison of any kind occurs here.
    """
    records = await engine.repository.requests(record.transfer_id)
    material = _same_transfer_material_cohort(records, record)
    if len(material) < 2:
        return False  # Case A: no sibling cohort, unchanged immediate materialization.

    if disposition == "bootstrap_unprovable":
        # This record's own structural incapability is ALREADY a durable
        # fact from an earlier turn -- re-running self-evidence every tick
        # while merely waiting on a sibling would re-fingerprint a
        # permanently-unsampleable candidate forever, defeating the point
        # of recording the fact durably. Only the sibling-capability
        # question can still change tick to tick.
        record_key = logical_key(incoming[0])
        capable = await _bootstrap_capable_siblings(engine, record, material, record_key)
        if capable:
            _decision(record, incoming, "hold_unresolved", "bootstrap_unprovable", mapping_cardinality=len(capable))
            return True
        await _proof_disposition(record.id, "independent", "", clear_retry=True, preserve_reason=True)
        _decision(record, incoming, "independent", "bootstrap_unprovable_fallback", mapping_cardinality=0)
        return False

    evidence = await _bootstrap_self_evidence(incoming, engine.registry, context)
    if evidence.kind == EvidenceKind.UNAVAILABLE:
        if await _await_evidence_input(engine, record, incoming, context):
            return True
        if evidence.retryable:
            provisional = await _may_admit_provisional_writer(
                engine, record, incoming, evidence, material, logical_key(incoming[0]),
            )
            if await _schedule_proof_retry(
                engine, record, incoming, evidence, mapping_cardinality=0,
                exhaustion_disposition=_PROVISIONAL_DISPOSITION if provisional else "exhausted",
            ):
                return True
            # Bounded self-proof budget exhausted. Identity remains unresolved
            # -- absence of proof is not proof of independence -- so it is
            # never recorded as such. Exhaustion answers "identity cannot be
            # proven automatically", not "no candidate may ever make progress":
            # when no canonical writer exists and this evidence is in the
            # eligible class, the exhaustion transaction has already durably
            # recorded this request as the cohort's one PROVISIONAL writer.
            # Otherwise it stays held rather than ever becoming a writer.
            if provisional:
                _decision(record, incoming, "provisional_writer", evidence.reason,
                          evidence=evidence, mapping_cardinality=0)
                return False
            _decision(record, incoming, "hold_unresolved", evidence.reason or "sampler_unavailable",
                      evidence=evidence, mapping_cardinality=0)
            return True
        # Structurally non-retryable (e.g. no sampling capability at all for
        # this executor, or a candidate its sampler cannot route at all):
        # this is NOT affirmative proof of distinctness, and NOT even proof
        # that this source is a viable physical writer -- so arrival order
        # alone must never let it claim seed authority while a SIBLING that
        # could still produce genuine evidence has not yet had its own turn
        # (Case D). Record this durable fact about THIS record first (so a
        # sibling's own later capability check can tell "already tried and
        # structurally can't" apart from "hasn't tried yet" -- without that
        # distinction, an all-structurally-incapable cohort would have every
        # member wait on every other member forever, violating Case E from
        # the opposite direction).
        await _proof_disposition(record.id, "bootstrap_unprovable", evidence.reason, clear_retry=True)
        record_key = logical_key(incoming[0])
        capable = await _bootstrap_capable_siblings(engine, record, material, record_key)
        if capable:
            _decision(record, incoming, "hold_unresolved", evidence.reason or "sampler_unsupported",
                      evidence=evidence, mapping_cardinality=len(capable))
            return True
        # Every OTHER material sibling has also reached a state that can
        # never independently produce a viable seed (already structurally
        # unprovable itself, already durably exhausted, or terminally
        # failed) -- this is now a deterministic degraded fallback for a
        # cohort that can never produce comparative evidence at all, never
        # an ordinal race outcome: any later-resolving sibling that CAN
        # sample still runs the unchanged pairwise mapping against whatever
        # this seeds, and one that also cannot sample reaches this same
        # steady-state "independent" conclusion on its own later turn
        # (line ~447 below), not by copying this one's disposition.
        await _proof_disposition(record.id, "independent", evidence.reason, clear_retry=True)
        _decision(record, incoming, "independent", evidence.reason or "sampler_unsupported",
                  evidence=evidence, mapping_cardinality=0)
        return False

    if disposition == "pending":
        # DP 1.0.12 secondary-residue normalization: this seed recovered
        # after one or more transient bootstrap self-probe attempts -- clear
        # the retry timer/disposition through the existing disposition owner
        # so a successfully admitted canonical seed never keeps the stale
        # 'pending' row production transfer 266 showed on its eventual
        # canonical owner.
        await _proof_disposition(record.id, "recovered", evidence.reason, clear_retry=True, preserve_reason=True)
    _decision(record, incoming, "bootstrap_seed", evidence.reason, evidence=evidence, mapping_cardinality=0)
    return False


async def _hold_for_collection_owner(engine, record, incoming) -> bool:
    """DP 1.0.13 collection ownership: a member of a transfer already proven to
    be the same multi-member collection as an earlier admitted transfer (its
    collection owner, ``CanonicalOwnership.collection_owner``) must not become
    an independent writer merely because the owner's corresponding member has
    not resolved yet -- nothing canonical can pair with it until it does.
    True (the request stays durably MATERIALIZING, re-evaluated by the
    ordinary scheduler) while the owner still has an unresolved leaf that could
    be this member: its prospective logical key is this member's key, or not
    yet known (``_could_compete``). Once that leaf resolves the ordinary
    mapping decides -- attach to it, or a real distinction -- and once it can
    no longer resolve (failed, skipped, transfer settled) nothing holds."""
    owner = await engine.canonical.collection_owner(record.transfer_id)
    if owner is None:
        return False
    record_key = logical_key(incoming[0])
    members = await engine.repository.requests(owner)
    parents = {item.parent_id for item in members if item.parent_id is not None}
    if not any(
        item.id not in parents and item.state in _PENDING_STATES
        and _could_compete(_prospective_logical_key(item), record_key)
        for item in members
    ):
        return False
    _decision(record, incoming, "hold_collection_owner", f"collection_owner_{owner}_member_unresolved")
    return True


async def converge_collection_ownership(engine, transfer_id: int) -> int:
    """Converge every inverted member ``transfer_id`` takes part in on its
    collection owner; returns how many converged.

    An inversion exists only where a later transfer's member became canonical
    before the owner's matching member resolved -- before the collection
    evidence existed, since ``_hold_for_collection_owner`` holds it afterwards
    (and ``CanonicalOwnership.lower_materializing`` already fences an owner
    member that has resolved but not yet materialized). The owner's member
    takes the coordinate the ONE destination rule derives for it, under the
    same path lock every materialization allocates under, with the demoted
    artifact's own coordinate released. The handoff itself -- recovery claim,
    retirement of any writer the later canonical has, the ownership
    transaction -- is the recovery owner's ``converge_collection_member``; a
    handoff that cannot complete now (claim held elsewhere, retirement
    uncertain) changes nothing and is attempted again on the next decision."""
    converged = 0
    for inversion in await engine.canonical.collection_inversions(transfer_id):
        transfer = await engine.repository.get(inversion.record.transfer_id)
        if transfer is None:
            continue
        relative = engine._materialization_relative(inversion.record, inversion.candidates[0], transfer)
        async with engine._paths_lock:
            occupied = await engine.repository.occupied_paths() - {str(inversion.canonical.target).casefold()}
            try:
                target = engine._unique_target(inversion.record, relative, occupied)
            except TransferError:
                continue
            if await engine.converge_collection_member(inversion, str(target)):
                converged += 1
                _decision(inversion.record, inversion.candidates, "collection_converged",
                          f"from_artifact_{inversion.canonical.id}", mapping_cardinality=1)
    return converged


# Completed-material reuse (DP 1.0.14): how many completed or live owners one
# decision may compare past their names -- bounded work, never a scan.
COMPLETED_REUSE_LIMIT = 4

# Completed-material reuse (DP 1.0.14) trace reasons, written to the request's
# ``equivalence_reason`` by the one disposition writer. Stable machine codes;
# never shown as copy.
NO_EQUIVALENCE_TARGET = "no_equivalence_target"
COMPLETED_MATERIAL_REUSED = "completed_material_reused"
COMPLETED_REUSE_UNAVAILABLE = "completed_reuse_unavailable"
COMPLETED_REUSE_CONTRADICTED = "completed_reuse_contradicted"
COMPLETED_REUSE_INVALIDATED = "completed_reuse_invalidated"
# A potential target (eligible by scope, size and shape) whose local material
# is missing, unsafe or not the recorded file: excluded before any comparison.
COMPLETED_REUSE_MATERIAL_INVALID = "completed_reuse_material_invalid"


async def _standalone_request(engine, record, incoming) -> bool:
    """``record`` asks for one whole standalone object -- no collection member
    slot -- and is the only material leaf of its submission."""
    if record.entry is not None and not record.entry.whole_resource:
        return False
    if any(str(candidate.relative_path or "").strip() for candidate in incoming):
        return False
    return len(_same_transfer_material_cohort(await engine.repository.requests(record.transfer_id), record)) == 1


async def _incoming_size(engine, record, incoming, context) -> tuple[int | None, str]:
    """The exact size ``record``'s object reports, or learns from ONE bounded
    sample of a durable route through this decision's evidence context (the
    later comparison reuses that very acquisition). A provider-issued
    transient route is never probed for it, and no probe is spent at all
    unless some completed object lies within the request's principal scope."""
    sizes = {int(candidate.expected_bytes) for candidate in incoming if int(candidate.expected_bytes or 0) > 0}
    if len(sizes) == 1:
        return next(iter(sizes)), ""
    if sizes:
        return None, f"{COMPLETED_REUSE_UNAVAILABLE}:size_disagreement"
    if not await engine.canonical.completed_reuse_possible(record):
        return None, NO_EQUIVALENCE_TARGET
    reason = "transient_route"
    for candidate in incoming:
        if any(endpoint.transient for endpoint in candidate.endpoints):
            continue
        evidence = await self_evidence(candidate, engine.registry, context)
        if evidence.total_bytes > 0:
            return int(evidence.total_bytes), ""
        reason = evidence.reason or "sampler_unavailable"
    return None, f"{COMPLETED_REUSE_UNAVAILABLE}:{reason}"


async def _reuse_completed_material(engine, record, incoming, context) -> tuple[bool, str]:
    """Satisfy a standalone request from already-completed canonical material
    it is PROVEN by content to be -- whatever its name, host, URL or lineage.

    Returns ``(landed, reason)``. ``reason`` is the trace code of what happened
    (empty when the step does not apply: a collection member, or not the sole
    material leaf). Nothing here holds: every outcome but a landing returns
    to the caller's ordinary admission at once. The proof is the existing
    individual proof alone -- the artifact's current local material and the
    incoming route sampled with one geometry, equal at full first+last
    windows and total length (``mirrors.material_evidence``); a name, size,
    prefix, resolver attestation or unavailable proof never satisfies it, and
    a comparable strong digest of the completed artifact that contradicts
    the incoming route's decides against it whatever the samples say.
    Before landing the material is sampled again (an externally replaced file
    is not the object that was proven) and ``attach`` re-checks, inside its
    transaction, the completed generation, ownership and principal scope and
    the identity of the very file that final sample read.

    Trace, by precedence: landed (``completed_material_reused:<evidence>``),
    invalidated before attachment, proof attempted and unavailable,
    contradicted, every potential target's material invalid, no eligible
    target."""
    if engine.material_sampler is None or not await _standalone_request(engine, record, incoming):
        # No local-material sampling capability composed, or not a standalone
        # request: the step does not apply (nothing probed, nothing traced).
        return False, ""
    size, reason = await _incoming_size(engine, record, incoming, context)
    if size is None:
        return False, reason
    targets, excluded = await engine.canonical.completed_reuse_targets(record, size)
    if not targets:
        return False, COMPLETED_REUSE_MATERIAL_INVALID if excluded else NO_EQUIVALENCE_TARGET
    unavailable = contradicted = ""
    material_invalid = False
    for target in targets:
        sampled = await engine.material_fingerprint(target.artifact)
        if sampled is None:
            material_invalid = True
            continue
        local = sampled.fingerprint
        reference = material_reference(target.artifact.candidates, target.artifact.selected, target.size_bytes)
        # Every incoming source's digests first: a source that would prove
        # never conceals another's contradiction (``mirrors.integrity_veto``).
        evidence = integrity_veto((reference,), incoming) if reference is not None else None
        for candidate in (() if evidence is not None else incoming):
            evidence = await material_evidence(local, reference, candidate, engine.registry, context)
            if evidence.proves_individual or evidence.failure_class == EvidenceFailureClass.CONTRADICTORY:
                break
        if evidence is None or not evidence.proves_individual:
            if evidence is not None and evidence.failure_class == EvidenceFailureClass.CONTRADICTORY:
                contradicted = contradicted or evidence.reason
            elif evidence is not None:
                # A prefix-only match is not individual proof.
                unavailable = unavailable or (evidence.reason if evidence.kind == EvidenceKind.UNAVAILABLE
                                              and evidence.reason else "prefix_only")
            continue
        current = await engine.material_fingerprint(target.artifact)
        if (current is None or current.fingerprint.signature != local.signature
                or current.fingerprint.total_bytes != local.total_bytes
                or not await engine.canonical.attach(target.artifact, record, incoming, size,
                                                     reuse=replace(target, identity=current.identity))):
            _decision(record, incoming, "completed_reuse_invalidated", COMPLETED_REUSE_INVALIDATED,
                      evidence=evidence, mapping_cardinality=len(targets))
            return False, COMPLETED_REUSE_INVALIDATED
        await _proof_disposition(record.id, "recovered", f"{COMPLETED_MATERIAL_REUSED}:{evidence.kind}",
                                 clear_retry=True)
        _decision(record, incoming, "consolidated_completed", COMPLETED_MATERIAL_REUSED,
                  evidence=evidence, mapping_cardinality=len(targets))
        return True, COMPLETED_MATERIAL_REUSED
    if unavailable:
        return False, f"{COMPLETED_REUSE_UNAVAILABLE}:{unavailable}"
    if contradicted:
        return False, f"{COMPLETED_REUSE_CONTRADICTED}:{contradicted}"
    return False, COMPLETED_REUSE_MATERIAL_INVALID if material_invalid or excluded else NO_EQUIVALENCE_TARGET


async def _completed_material_or_record(engine, record, incoming, context) -> bool:
    """Try completed-material reuse; when it does not land, record its trace
    reason (the disposition stays undecided) and let ordinary admission go on."""
    landed, reason = await _reuse_completed_material(engine, record, incoming, context)
    if not landed and reason:
        await _proof_disposition(record.id, "", reason)
        _decision(record, incoming, "completed_reuse_fallback", reason)
    return landed


async def _admit_without_owner(engine, record, incoming, disposition: str, context) -> bool:
    """The decision of a request with no canonical owner to pair with."""
    if await _hold_for_collection_owner(engine, record, incoming):
        return True
    # No live or lineage owner: already-completed material it is proven to
    # be may still satisfy a standalone request -- never by name or size.
    if await _completed_material_or_record(engine, record, incoming, context):
        return True
    return await _bootstrap_admission(engine, record, incoming, disposition, context)


async def identification_contribution(engine, record, candidates) -> bool:
    """The equivalence owner's one decision for a request's early
    IDENTIFICATION (``ResolutionResult.identification``): attach it as a proven
    alternate of an existing canonical owner, or decide nothing.

    Exactly ``coordinate_collection``'s individual-proof fast path, and
    nothing else of it: the same targets (``equivalence_targets``), the same
    mapping and pairing (``_mapping``, ``_name_independent_targets``), the same
    proof (``proves_individual``) and the same atomic attach and ``recovered``
    disposition. The identified candidate holds no execution material, and
    its evidence context binds no authentication, so no proof here samples,
    issues or unlocks anything: only evidence decided without sampling
    (strong integrity, resolver attestation, a contradiction) can decide.

    ``True``: attached. ``False``: nothing was decided and nothing is written --
    no disposition, hold, retry or evidence question -- so the ordinary
    resolution that follows decides from current truth with its full cohort
    semantics (``coordinate_collection``), as if no identification had run.
    An identified source never becomes a canonical owner or a writer."""
    incoming = _normalized_candidates(record, candidates)
    if not incoming or await _disposition(record.id):
        return False
    canonicals = await engine.canonical.equivalence_targets(record)
    if not canonicals:
        return False
    mapping = await _mapping(canonicals, incoming, engine.registry, EvidenceContext(),
                             await _name_independent_targets(engine, record, incoming, canonicals))
    if not mapping.matched or not mapping.evidence.proves_individual:
        _decision(record, incoming, "identification_unmatched",
                  mapping.evidence.reason if mapping.evidence is not None else "no_unique_mapping",
                  evidence=mapping.evidence, mapping_cardinality=mapping.cardinality)
        return False
    attached = await engine.canonical.attach(
        mapping.primary, record, incoming, mapping.evidence.total_bytes, past_name=mapping.past_name,
    )
    if attached:
        await _proof_disposition(
            record.id, "recovered", mapping.evidence.kind, clear_retry=True, preserve_reason=True,
        )
    _decision(record, incoming, "identification_consolidated" if attached else "identification_unmatched",
              mapping.evidence.kind, evidence=mapping.evidence, mapping_cardinality=1)
    return attached


async def coordinate_collection(engine, record, candidates, context: EvidenceContext | None = None) -> bool:
    """Coordinate one request before ordinary path allocation.

    True means this invocation has either attached the request or deliberately
    left it in durable MATERIALIZING state while a viable weak-evidence cohort,
    bounded proof retry, or evidence acquisition awaiting operator input is
    incomplete. False means ordinary materialization may continue immediately.

    ``context`` is the materialization decision's one evidence context (it may
    carry the transient input of an answered evidence challenge); a caller
    without one gets a fresh context scoped to this call.
    """
    incoming = _normalized_candidates(record, candidates)
    if not incoming:
        return False
    # Once this request has a durable disposition, re-entering full proof
    # acquisition on every scheduler tick would either re-litigate an
    # affirmative decision that already stands, or -- for "exhausted" --
    # hot-loop automatic proof sampling against a budget that has already
    # stopped (DP 1.0.12 Section 4.3, quiescence). Independent-class
    # dispositions (an affirmative prior decision) authorize materialization
    # immediately; held-class dispositions ("exhausted": identity remains
    # unresolved) keep the writer barrier up without doing any further proof
    # work this tick. "provisional" (the one bootstrap writer admitted after
    # eligible proof exhaustion) likewise authorizes its own request's writer
    # without re-litigating proof, while identity stays unresolved.
    #
    # "unverified" is terminal only while its exact target remains a valid
    # non-failed target (DP 1.0.13): when that artifact has terminally failed
    # the association -- not the identity question -- is stale. Only that
    # exact association is cleared (compare-and-set), and whatever the durable
    # disposition is afterwards -- cleared here, or a newer decision another
    # worker made -- is obeyed in THIS call: a cleared request continues into
    # the ordinary mapping/bootstrap logic below against current canonical
    # truth. A live target keeps the hold exactly as before.
    disposition = await _disposition(record.id)
    if disposition == _UNVERIFIED_DISPOSITION:
        stale_target = await engine.repository.failed_unverified_target(record.id)
        if stale_target is not None:
            if await _invalidate_stale_target(record.id, stale_target):
                _decision(record, incoming, "stale_target_released", "canonical_target_failed")
                if not await engine._live(record.transfer_id):
                    # A settled contributor whose association lost its premise
                    # owes work again: it returns to the ordinary lifecycle,
                    # whose next decision starts from current canonical truth.
                    await engine.canonical.reopen(record.transfer_id)
                    return True
            disposition = await _disposition(record.id)
    if disposition in _INDEPENDENT_DISPOSITIONS or disposition == _PROVISIONAL_DISPOSITION:
        return False
    if disposition in _HELD_DISPOSITIONS and not await _reconsideration_due(engine, record.id):
        # Held. A TEMPORARILY unproven hold whose scheduled reconsideration is
        # due gets ONE ordinary proof below (it stays held unless that proof
        # decides); every other hold does no proof work at all.
        return True
    if disposition == _UNVERIFIED_DISPOSITION:
        # A due reconsideration of an association proves against exactly its
        # associated artifact -- the one path, live or settled contributor.
        return await reconsider_association(
            engine, record, incoming, context if context is not None else EvidenceContext())

    # One evidence context for THIS decision only: the primary mapping, the
    # resolved-sibling re-verification, the collection walk and the bootstrap
    # self-proof below all reuse what this call has already acquired. It goes
    # out of scope with the decision, so the next scheduler decision re-acquires.
    context = context if context is not None else EvidenceContext()
    # Every canonical material owner this request may be proven equivalent to,
    # live or completed (``CanonicalOwnership.equivalence_targets``): lifecycle
    # decides what a match means (``attach``), never whether it is visible.
    canonicals = await engine.canonical.equivalence_targets(record)
    if not canonicals:
        return await _admit_without_owner(engine, record, incoming, disposition, context)

    current_mapping = await _mapping(canonicals, incoming, engine.registry, context,
                                     await _name_independent_targets(engine, record, incoming, canonicals))
    unresolved = current_mapping.exhausted_unresolved
    if (unresolved is not None and unresolved.retryable and unresolved.reason != REMOTE_CAPACITY_REASON
            and await _schedule_proof_retry(engine, record, incoming, unresolved, mapping_cardinality=0,
                                            exhaustion_disposition="")):
        # This may be another source of a file whose own source is exhausted:
        # the ordinary bounded proof retries come before an independent copy.
        return True
    if (not current_mapping.matched and current_mapping.outcome != MappingOutcome.CONTRADICTORY
            and all(item.state == "error" for item in canonicals)):
        # Only exhausted owners, and none proven to be this file: there is no
        # writer to pair with, exactly as with no canonical owner at all.
        return await _admit_without_owner(engine, record, incoming, disposition, context)
    if not current_mapping.matched:
        # A proven distinction needs no further evidence; anything else that
        # this request's own evidence could still decide waits for its input.
        if current_mapping.outcome != MappingOutcome.CONTRADICTORY and await _await_evidence_input(
                engine, record, incoming, context):
            return True
        evidence = current_mapping.evidence
        if _must_hold(current_mapping):
            if await _hold_unresolved(
                engine, record, incoming, evidence, mapping_cardinality=current_mapping.cardinality,
                target=current_mapping.unverified_target,
            ):
                return True
            # Automatic proof acquisition has stopped (retry budget spent, or
            # the evidence is not retryable) and _hold_unresolved persisted a
            # held disposition ('unverified' beside its one plausible target,
            # otherwise 'exhausted') and cleared retry_at. Identity remains
            # unresolved -- absence of proof is not proof of non-equivalence
            # (DP 1.0.12 Section 4.1) -- so this request stays held rather
            # than authorizing a writer.
            _decision(record, incoming, "hold_unresolved", evidence.reason or "sampler_unavailable",
                      evidence=evidence, mapping_cardinality=current_mapping.cardinality)
            return True
        if current_mapping.outcome == MappingOutcome.NONPAIRING and await _hold_for_collection_owner(
                engine, record, incoming):
            return True
        # Affirmatively contradictory (proven distinct), structurally
        # non-pairing (a cheap pairing rejection), or structurally unprovable
        # (the existing degraded fallback). Unresolved evidence from an
        # attempted proof is never one of them.
        landed, reuse_reason = await _reuse_completed_material(engine, record, incoming, context)
        if landed:
            return True
        disposition = _released_disposition(current_mapping)
        await _proof_disposition(
            record.id, disposition,
            reuse_reason if reuse_reason and reuse_reason != NO_EQUIVALENCE_TARGET else evidence.reason,
            clear_retry=True)
        _decision(record, incoming, "independent", evidence.reason or "no_unique_mapping",
                  evidence=evidence, mapping_cardinality=current_mapping.cardinality)
        return False
    current_primary, current_evidence = current_mapping.primary, current_mapping.evidence

    # Strong integrity and full first+last proof retain the existing immediate
    # single-artifact fast path and never wait for siblings.
    if current_evidence.proves_individual:
        # A match whose PROOF rests on the name-independent contract (the
        # proving pair differs in name -- whatever other, unproven sources
        # are named) re-checks that contract's one-account rule inside the
        # attaching transaction; refused, the next decision is name-bound.
        attached = await engine.canonical.attach(
            current_primary, record, incoming, current_evidence.total_bytes,
            past_name=current_mapping.past_name,
        )
        if attached:
            await _proof_disposition(
                record.id, "recovered", current_evidence.kind, clear_retry=True, preserve_reason=True,
            )
        _decision(record, incoming, "consolidated_individual" if attached else "revalidate_retry",
                  current_evidence.kind, evidence=current_evidence, mapping_cardinality=1)
        if not attached:
            # The proven owner may have just completed outside this request's
            # lineage (the completion-transition race): re-evaluate it as the
            # completed material it now is, against its current generation,
            # rather than admit a second writer for the same object.
            return await _completed_material_or_record(engine, record, incoming, context)
        return attached

    if current_evidence.kind != EvidenceKind.PREFIX_CONTENT_SAMPLE:
        await _proof_disposition(record.id, "independent", current_evidence.reason, clear_retry=True)
        _decision(record, incoming, "independent", current_evidence.reason,
                  evidence=current_evidence, mapping_cardinality=1)
        return False

    records = await engine.repository.requests(record.transfer_id)
    material = _same_transfer_material_cohort(records, record)
    if len(material) < 2:
        if current_evidence.retryable:
            if await _schedule_proof_retry(
                engine, record, incoming, current_evidence, mapping_cardinality=1,
            ):
                return True
            _decision(record, incoming, "hold_unresolved", "single_member_prefix",
                      evidence=current_evidence, mapping_cardinality=1)
            return True
        await _proof_disposition(record.id, "independent", "single_member_prefix", clear_retry=True)
        _decision(record, incoming, "independent", "single_member_prefix",
                  evidence=current_evidence, mapping_cardinality=1)
        return False

    # DP 1.0.12 consolidation corrective, Remediation 4 integration: a sibling
    # the equivalence owner has already settled as a terminal UNVERIFIED
    # association has durably LEFT this collection hypothesis. It can never
    # become a writer, it owes no material work, and no further automatic
    # proof will ever be acquired for it -- so it is neither a pending proof
    # opportunity (which would hold every decidable sibling forever) nor a
    # member of the denominator below (dropping it from the walk alone would
    # make the cohort look permanently "incomplete" and release everyone to
    # independence -- a cohort-wide release, which is exactly what must not
    # happen). Whether this transfer is a multi-member cohort at all is still
    # judged on the full ``material`` set above, so a genuine cohort never
    # collapses into the single-member path because a sibling settled.
    # Every remaining member still decides on its OWN evidence through the
    # unchanged mapping/attach machinery: the completeness and distinctness
    # checks below are unchanged, so genuine ambiguity still HOLDs and nothing
    # here makes weak PREFIX evidence stronger than it is.
    settled = set()
    for sibling in material:
        if sibling.id != record.id and await _disposition(sibling.id) == _UNVERIFIED_DISPOSITION:
            settled.add(sibling.id)
    cohort = tuple(sibling for sibling in material if sibling.id not in settled)

    mappings = {}
    pending = False
    for sibling in cohort:
        if sibling.state in _PENDING_STATES:
            pending = True
            continue
        if sibling.state in {"failed", "input_required"}:
            await _release_cohort(material, f"sibling_{sibling.state}")
            _decision(record, incoming, "independent", f"sibling_{sibling.state}", evidence=current_evidence)
            return False
        if sibling.state == "resolved":
            # DP 1.0.12 CANON-001 follow-up: an already-resolved sibling's
            # own durable canonical must not be trusted as "accounted for"
            # merely because it exists -- that would let a genuinely
            # divergent member (one that already independently materialized
            # BEFORE this walk ran, purely due to scheduling timing) slip
            # past the same mismatch check every other material member
            # gets, silently keeping the other siblings' consolidation alive
            # when the whole weak-evidence collection hypothesis should
            # dissolve (Section 8.1.5). Re-verify with the identical
            # evidence machinery first.
            resolved_sibling_candidates = _normalized_candidates(
                sibling, await engine.repository.resolved_candidates(sibling.id),
            )
            # A canonical whose ONLY candidate is this same sibling's own
            # (nothing else attached to it yet) can never be compared against
            # itself: `_mapping` would report a cheap `same_candidate`
            # pairing rejection, which is an absence of alternative evidence,
            # never a genuine mismatch -- excluding exactly that trivial case
            # (and only that case) still lets a real divergence show up via
            # comparison against every OTHER canonical (including a
            # genuinely-distinct sibling's own separate self-owned
            # canonical, e.g. a mismatched member that raced ahead and
            # materialized independently -- the Section 8.1.5 case this
            # re-verification exists to catch).
            own_ids = {candidate.id for candidate in resolved_sibling_candidates}
            verification_pool = tuple(
                item for item in canonicals
                if not (len(item.candidates) == 1 and item.candidates[0].id in own_ids)
            )
            if resolved_sibling_candidates and verification_pool:
                verification = await _mapping(
                    verification_pool, resolved_sibling_candidates, engine.registry, context,
                )
                if not verification.matched:
                    evidence = verification.evidence
                    if _must_hold(verification):
                        # Bound this re-probe on the CURRENT record's own
                        # existing retry budget/timer (this sibling is
                        # already durably 'resolved', not 'materializing',
                        # so _schedule_proof_retry cannot persist a budget
                        # against ITS row -- see _schedule_proof_retry's
                        # state=='materializing' guard). Once the current
                        # record's own budget exhausts -- or immediately, for
                        # evidence that is not retryable -- its disposition
                        # becomes 'exhausted' and the top-of-function
                        # quiescence check short-circuits all future ticks
                        # without further sampling -- never an unbounded
                        # hot-loop against an already-resolved sibling.
                        if await _hold_unresolved(
                            engine, record, resolved_sibling_candidates, evidence,
                            mapping_cardinality=verification.cardinality,
                        ):
                            pending = True
                            continue
                        _decision(record, incoming, "hold_unresolved", evidence.reason or "resolved_sibling_reverify",
                                  evidence=evidence, mapping_cardinality=verification.cardinality)
                        return True
                    await _release_cohort(material, evidence.reason or "collection_mapping_incomplete")
                    _decision(record, incoming, "independent", evidence.reason or "collection_mapping_incomplete",
                              evidence=evidence, mapping_cardinality=verification.cardinality)
                    return False
            # A same-transfer sibling that is itself the established
            # canonical owner (the first of this cohort to materialize, with
            # nothing attached to it yet) has no durable origin/binding row
            # of its own until something later attaches and formalizes it
            # (transfers.canonical.CanonicalOwnership.attach()'s lazy
            # self-heal, DP 1.0.12 Section 6) -- but it is already
            # unambiguously present in ``canonicals`` by durable id, so that
            # is checked first rather than treating "no origin yet" as
            # "materialized independently."
            self_owned = next((item for item in canonicals if item.request_id == sibling.id), None)
            canonical_id = self_owned.id if self_owned is not None else await _durable_mapping(engine, sibling.id)
            if canonical_id is None:
                await _release_cohort(material, "sibling_materialized")
                _decision(record, incoming, "independent", "sibling_materialized", evidence=current_evidence)
                return False
            mappings[sibling.id] = (canonical_id, None, None, None)
            continue
        if sibling.state != "materializing":
            await _release_cohort(material, f"sibling_{sibling.state}")
            _decision(record, incoming, "independent", f"sibling_{sibling.state}", evidence=current_evidence)
            return False
        if sibling.retry_at > engine.clock():
            pending = True
            continue
        if sibling.id != record.id:
            # A sibling already durably held (exhausted: identity unresolved,
            # automatic proof retries stopped) must not be re-sampled every
            # time a DIFFERENT sibling's own coordinate_collection call walks
            # this cohort -- that would hot-loop proof acquisition against an
            # already-exhausted budget (DP 1.0.12 Section 4.3). It also must
            # not release the cohort merely for being unresolved (Section
            # 4.1/8.1.6); stay pending until it resolves or later evidence
            # recovers it.
            sibling_disposition = await _disposition(sibling.id)
            if sibling_disposition in _HELD_DISPOSITIONS:
                pending = True
                continue
            if sibling_disposition in _INDEPENDENT_DISPOSITIONS:
                await _release_cohort(material, f"sibling_{sibling_disposition}")
                _decision(record, incoming, "independent", f"sibling_{sibling_disposition}",
                          evidence=current_evidence)
                return False

        sibling_candidates = incoming if sibling.id == record.id else _normalized_candidates(
            sibling, await engine.repository.resolved_candidates(sibling.id),
        )
        if not sibling_candidates:
            pending = True
            continue
        match = current_mapping if sibling.id == record.id else await _mapping(
            canonicals, sibling_candidates, engine.registry, context,
        )
        if not match.matched:
            evidence = match.evidence
            if (sibling.id != record.id and match.outcome != MappingOutcome.CONTRADICTORY
                    and context.requirement_for(sibling_candidates) is not None):
                # That sibling's own evidence needs its operator's input; its
                # own turn raises the challenge. Nothing is decided for it here.
                pending = True
                continue
            if _must_hold(match):
                # A bounded retry is scheduled, or -- once the retry budget is
                # spent, or for evidence that is not retryable -- this ONE
                # sibling is durably held (_hold_unresolved). Identity remains
                # unresolved for it -- that alone must never release the rest
                # of the cohort to independence (Section 8.1.6): a sibling
                # that merely could not acquire fresh proof is not affirmative
                # evidence of anything. Hold the whole collection decision
                # instead; a genuinely distinct/contradictory sibling
                # (handled below) is the only thing that still releases the
                # cohort.
                await _hold_unresolved(
                    engine, sibling, sibling_candidates, evidence, mapping_cardinality=match.cardinality,
                    target=match.unverified_target,
                )
                pending = True
                continue
            # Affirmatively contradictory (proven distinct), structurally
            # non-pairing, or structurally unprovable (existing degraded
            # fallback). This sibling really is independent, so the
            # weak-evidence collection hypothesis for the WHOLE cohort is
            # disproven -- release every member to independent
            # materialization (existing, unchanged behavior).
            await _proof_disposition(sibling.id, _released_disposition(match), evidence.reason, clear_retry=True)
            await _release_cohort(material, evidence.reason or "collection_mapping_incomplete")
            _decision(record, incoming, "independent", evidence.reason or "collection_mapping_incomplete",
                      evidence=evidence, mapping_cardinality=match.cardinality)
            return False
        primary, evidence = match.primary, match.evidence
        mappings[sibling.id] = (primary.id, primary, evidence, sibling_candidates)

    # MATERIALIZING plus retry_at is the existing durable scheduler seam. No
    # duplicate writer is created while either sibling resolution or bounded
    # proof acquisition can still converge safely.
    if pending:
        _decision(record, incoming, "pending_collection", "sibling_or_proof_pending",
                  evidence=current_evidence, mapping_cardinality=len(mappings))
        return True
    if len(mappings) != len(cohort):
        await _release_cohort(material, "collection_incomplete")
        _decision(record, incoming, "independent", "collection_incomplete", evidence=current_evidence)
        return False

    canonical_ids = [item[0] for item in mappings.values()]
    if len(canonical_ids) != len(set(canonical_ids)):
        await _release_cohort(material, "ambiguous_mapping")
        _decision(record, incoming, "independent", "ambiguous_mapping",
                  evidence=EquivalenceEvidence(EvidenceKind.UNAVAILABLE, reason="ambiguous_mapping"),
                  mapping_cardinality=len(canonical_ids))
        return False

    attached_current = False
    for sibling in cohort:
        canonical_id, primary, evidence, sibling_candidates = mappings[sibling.id]
        if evidence is None:
            if sibling.id == record.id:
                attached_current = True
            continue
        if primary is None:
            primary = next((item for item in canonicals if item.id == canonical_id), None)
        if primary is None:
            if sibling.id == record.id:
                await _release_cohort(material, "canonical_disappeared")
                _decision(record, incoming, "independent", "canonical_disappeared", evidence=current_evidence)
                return False
            continue
        attached = await engine.canonical.attach(
            primary, sibling, sibling_candidates, evidence.total_bytes,
        )
        if attached:
            await _proof_disposition(
                sibling.id, "recovered", evidence.kind, clear_retry=True, preserve_reason=True,
            )
        if sibling.id == record.id:
            attached_current = attached

    _decision(record, incoming, "consolidated_by_collection" if attached_current else "revalidate_retry",
              f"{len(mappings)}/{len(cohort)}", evidence=current_evidence,
              mapping_cardinality=len(mappings))
    return attached_current