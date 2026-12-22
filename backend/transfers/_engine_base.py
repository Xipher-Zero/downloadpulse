"""Universal transfer lifecycle.

Integrations supply facts through contracts. This owner admits requests, creates
durable attempts, applies retry policy, confirms possession, and orchestrates
cleanup and post-processing. It imports no concrete provider or executor.

Concurrency / mutation-fencing model (DP 1.0.12 leveling remediation)
-------------------------------------------------------------------------------
Four mechanisms exist. No transfer mutation command needs a fifth. This is an
audited claim, not an aspiration -- the table below names, for the actual
PRODUCTION stack (``transfers.convergence_engine.TransferEngine`` /
``transfers.recovery_repository.TransferRepository``), exactly which
mechanism(s) protect each command, verified by reading every override in the
leveled production engine MRO (``convergence_engine.TransferEngine`` ->
``engine.TransferEngine`` -> ``_engine_recovery.TransferEngine`` ->
``_engine_base.TransferEngine``; none of ``pause``/``resume``/``resume_all``/
``cancel``/``delete``/``select_artifact``/``submit``/``activate_candidate_command``
are further overridden below ``convergence_engine.TransferEngine`` except
where the table says so). A claim here that is not also proven by a named
regression test is not a claim this module makes.

1. **Per-transfer asyncio lock** (``self._transfer_locks``, initialized here,
   this class): used by ``resolve_pending()`` (this base class; held for a
   transfer exactly while that cycle has admitted resolution units of it in
   flight) and ``cancel()`` (this base class; production has no override).
   ``convergence_engine.TransferEngine`` -- the sole owner of every
   recovery/control decision, per CANON-001 -- also reaches into this same
   shared dict from its own ``retry()`` (both the operator-retry branch and
   the operator's ``reacquire=True`` terminal-transfer-reacquisition branch,
   the latter via ``_reacquire_transfer()``, which along with pause/resume/pause_all/
   resume_all/refresh/candidate-refresh scheduling is defined ONLY on
   ``convergence_engine.TransferEngine``; no lower class defines any of
   them). It is NOT used by ``select_artifact``, ``submit`` itself, or
   ``activate_candidate_command`` -- those commands are safe through
   mechanisms 2-4 below instead, not through this lock. Do not assume this
   lock protects a command not named in this paragraph.
2. **Per-execution-attempt convergence lock** (``self._convergence_lock``,
   this class): serializes every native pause/resume/observe/cancel call
   against ONE execution handle, across every caller that might touch it --
   ordinary scheduler observation (``_converge_execution``, entered for every
   observed execution; it mutates only through controls the current
   observation advertises),
   ``pause``/``resume``/``resume_all`` (via ``_converge_execution`` per
   artifact), and candidate activation's own old-writer retirement dance
   (``transfers.candidate_activation.activate_candidate``). Proven for
   "manual switch vs pause" and "manual switch vs ordinary scheduler
   execution observation" by
   ``tests/test_recovery_command_concurrency.py::test_manual_activation_vs_pause_is_deterministic``
   and ``::test_manual_activation_vs_scheduler_execution_observation_is_deterministic``.
3. **Exclusive recovery claim** (``transfers.recovery_execution
   .RecoveryClaim`` / ``TransferRepository.claim_recovery``, DB-backed):
   exclusive across every ``RecoveryTrigger`` INCLUDING
   ``USER_CANDIDATE_SWITCH`` -- a concurrent AUTO_RETRY, USER_RETRY, RESUME,
   or operator candidate switch for the same artifact can never interleave.
   Production ``resume``/``resume_all``/``retry`` route each artifact
   through this SAME claim system via ``recover_artifact(trigger=...)``, and
   so does every automatic failure path (``_recover_artifact`` ->
   ``recover_artifact(trigger=AUTO_RETRY)``) -- never a second, unclaimed
   mutation path. Proven for "manual switch vs RESUME/USER_RETRY/AUTO_RETRY"
   by
   ``test_manual_activation_vs_resume_is_generation_safe``,
   ``test_manual_activation_vs_retry_is_generation_safe``, and
   ``test_manual_activation_vs_auto_retry_is_generation_safe``.
4. **DB-transaction atomicity, including epoch-CAS** (every mutating
   repository method: ``BEGIN IMMEDIATE`` plus a fresh read immediately
   before the write): the ONLY layer protecting a command with no claim or
   per-attempt lock of its own -- ``delete()`` (bumps ``torrents
   .lifecycle_epoch``; nothing else does), ``select_artifact``/``retry``/
   ``cancel_with_execution_cleanup`` (each re-check ``expected_epoch=
   transfer.epoch`` before writing, so a DELETE that lands first is always
   detected rather than silently raced past), candidate activation's own
   commit (``transition_recovery`` refuses to apply once the transfer row
   already reads ``deleted``/``completed``/``consolidated``/``cancelled``),
   and parent-lifecycle aggregation (Sections 21-22,
   ``TransferRepository.aggregate_lifecycle`` /
   ``force_queued_for_autonomous_wait``, which runs on its own schedule and
   therefore cannot reasonably hold a claim or a per-transfer lock for its
   whole read-decide-write). Proven for "manual switch vs DELETE" by
   ``test_manual_activation_vs_delete_never_reauthorizes_or_corrupts``:
   whichever of the switch's ``transition_recovery`` commit or ``delete``'s
   own cleanup UPDATE reaches SQLite's write lock first is respected, and
   the other reads fresh (never stale) state before it writes, so it either
   cleanly no-ops (activation sees an already-deleted transfer) or still
   correctly retires whatever writer is currently authorized (delete's
   cleanup query re-reads ``authorized=1`` at commit time, never a
   pre-race id).

Ordering: (1) and (2) are acquired, when needed, OUTSIDE (3) -- a caller
already holding a recovery claim never needs (1)/(2) for the same artifact,
since (3) already excludes every other recovery-triggered mutation, though
(2) still applies underneath it for the specific execution-handle dance
(candidate activation's writer retirement acquires (2) while already holding
its (3) claim). (4) always applies last/innermost regardless of which of
(1)-(3), if any, guard the caller -- it is what makes even an unclaimed,
unlocked mutation (``delete``, ordinary progress persistence, plain
aggregation) safe against every other writer.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import math
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
import logging
import os
from pathlib import Path
import time
from weakref import WeakValueDictionary


# The artifact states with an execution that every reconcile pass observes
# through its executor: work the executor's runtime must be there for.
OBSERVED_EXECUTION_STATES = frozenset({"queued", "downloading", "unknown", "verifying", "paused"})

class ObservationBatch(dict):
    """One reconcile cycle's batched observations, by attempt id, with each
    attempt's durable write count (``TransferRepository.execution_writes``)
    read before it was observed: the freshness its persistence is checked
    against."""

    def __init__(self):
        super().__init__()
        self.writes: dict[str, int] = {}

from core.presentation_safety import safe_route_endpoint
from transfers.canonical import CanonicalOwnership, LocalMaterial
from transfers.contracts import (
    AccountIdentitySource, CandidateRefresh, CandidateRefreshContinuation, Cleanup, DiscoveryResolution, Inventory, ProviderInputContinuation,
    UpstreamSelection,
)
from transfers import codec, provider_choice
from transfers.errors import (
    Category, Domain, MutationOutcome, NormalizedError, Origin, QuotaScope, Recovery, Retryability, Stage,
    TransferError, quota_scope, unknown_failure,
)
from transfers.candidate_activation import reconcile_native_transition, resolve_candidate_index, retire_writer
from transfers import material as mat
from transfers.continuation import parks_on_pause, plan_continuation
from transfers.manual_queue_move import (
    RestartConfirmationRequired, affected_transfers, displaced, pause_discards_progress, resume_restarts,
)
from transfers.filesystem import (
    adoptable_material, destination, flush_payload, material_initially_absent, materialization_plan,
    open_payload, PayloadFacts, member_payload, payload_facts, payload_identity, payload_unchanged, read_payload,
    retire_materialization, retire_native_state, safe_name, validate_plan, verified_material_paths,
    verify_materialization,
)
from transfers.input_required import (
    AccessProof, AuthOutcome, EphemeralInputBroker, InputChallengeChanged, InputChallengeStore, InputRecipientUnknown,
    InputSubmissionRejected, authenticated, challenge_binding, challenge_recipient, credential_bearing,
    split_user_supplied,
)
from transfers.requests import auth_scope, direct_link_host
from transfers.request_context import RequestContext, request_contexts
from transfers.staged_input import StagedInputError
from transfers.models import (
    Artifact, ArtifactFingerprint, CancellationInitiator, Capability, CleanupAuthority, CleanupDirective, ContinuationCapability,
    DeliveryKind, DiscoveryDepth, DiscoveryLimits, DiscoveryResult, RemoteObjectKind,
    ExecutionActivity, ExecutionAttempt, ExecutionControl, ExecutionFootprint, ExecutionHandle, ExecutionObservation,
    ExecutionRequest, ExecutionSnapshot, ExecutionState, ExecutionSubject, ExecutionWork, ExecutorRuntimeCapability,
    FingerprintKind, InputChallenge,
    InputOrigin, InputReason, InputRequirement, MaterializationAdmissionKind, MaterializationKind, OutcomeKind,
    Ownership, ProviderObservation,
    RequestRecord, ResolutionAttempt, ResolutionResult, ResourceState, SizeKnowledge,
    TransferOutcome, TransferRequest, TransferCandidate, TransferState, new_identity,
)
from transfers.cohorts import _HELD_DISPOSITIONS, _disposition, _normalized_candidates, _proof_disposition
from transfers.mirrors import EvidenceContext, askable, shared_evidence, source_key
from transfers.policy import (
    TERMINAL_TRANSFER_STATES, TransferPolicy, alternate_interpretation_progresses, interpretation_absent,
    provider_attributable,
)
from transfers.registry import IntegrationRegistry
from transfers.repository import SelectionAuthority, TransferRepository
from transfers._repository_base import KnownProviderResource, terminal_cleanup_authority
from transfers.runtime_coordination import ExecutionRuntimeCoordinator, ExecutorDemand
from transfers.runtime_telemetry import EtaPresentation, ExecutionThroughputMeter, acquisition_eta


logger = logging.getLogger(__name__)


class _ServerAnswer(Exception):
    """A core-run discovery the server itself failed (``failure``), kept apart
    from what a provider concludes about a successful answer: only the former
    can establish that an interpretation does not provide a resource."""

    def __init__(self, failure: TransferError):
        super().__init__(str(failure))
        self.failure = failure


class _CleanupOwnershipLost(Exception):
    """The cleanup claim this worker held was taken over while its provider call
    was running; the call has been aborted and nothing may be finalized."""


class ProviderIssuanceRefusal(TransferError):
    """The bound provider's own answer to one request for fresh execution
    material (``TransferEngine._issued_material``): a failure that happened
    just now, at the provider -- never a stored error read again, and never a
    finding core made without asking (no provider able to issue, no issuing
    request). Its error is exactly the provider's normalized error."""


class ProviderIssuancePending(Exception):
    """The bound provider answered one request for fresh execution material
    for an artifact with its legitimate pending preparation
    (``CandidateRefreshContinuation``): no failure, nothing to retry -- the
    answer is handed to core's refresh preparation
    (``TransferEngine._hold_issuance_preparation``), which continues it."""

    def __init__(self, result):
        super().__init__("provider preparation pending")
        self.result = result
        self.record = None


# Request states the resolution scheduler may admit; every other state is
# owned by a later lifecycle stage (or is terminal) and is never resolution work.
_SCHEDULABLE_REQUEST_STATES = frozenset({"pending", "waiting", "materializing", "resolving"})
# The schedulable states whose work performs provider-resolution I/O (it takes
# a ``_resolution_slots`` slot). ``materializing`` (qualification: evidence,
# equivalence, the canonical decision) and ``resolving`` (reconciling an
# interrupted attempt) never ask a provider to resolve anything.
_PROVIDER_IO_REQUEST_STATES = frozenset({"pending", "waiting"})
# The finest a persisted readiness deadline is waited for: a deadline that is
# (by clock arithmetic) already due re-enters its transfer at the next
# boundary instead of spinning.
_DEADLINE_RESOLUTION_SECONDS = 0.01


class _ResolutionCycle:
    """Admission bookkeeping of ONE ``resolve_pending()`` cycle.

    Ephemeral by construction: created when a cycle starts, dropped when it
    ends, never persisted and never read by anything but the resolution
    scheduler. It records what this cycle already admitted; it holds no
    capacity truth (``_resolution_slots`` does) and no lifecycle truth (the
    repository does).
    """

    def __init__(self):
        # Set whenever an admission boundary opens: a provider slot was
        # released, an admitted unit finished, or a durable mutation made
        # resolution work runnable (``_resolution_opportunity``).
        self.opportunity = asyncio.Event()
        self.units: dict[asyncio.Task, int] = {}
        # Admitted units that may still claim a provider-resolution slot.
        self.slot_bound: set[asyncio.Task] = set()
        # Per entered transfer: its schedulable requests this cycle has not
        # served, as of the transfer's latest census of current durable truth
        # (``_resolution_census``). A request created by this cycle's own
        # work (e.g. a manifest child) is THIS cycle's work: the unit that
        # created it takes the census that finds it.
        self.remaining: dict[int, list[RequestRecord]] = {}
        # Request id -> the durable scheduling incarnation this cycle already
        # served (``None`` while that unit is still in flight). Re-reading
        # current truth therefore never admits an in-flight request twice and
        # never hot-loops a served request that still looks schedulable; only
        # a request this cycle has not seen, or one whose durable facts were
        # rewritten since it was served (a requeue), is work again.
        # A provider-input challenge id is recorded here too and stays
        # ``None``: one continuation per challenge identity per cycle.
        self.admitted: dict[str, tuple | None] = {}
        self.retired: set[int] = set()
        # Transfers ``_resolution_opportunity`` named since the scheduler last
        # re-entered them. Consumed by the scheduler at its own boundary, so a
        # census or liveness read that was already in progress when the
        # mutation landed can never overwrite the request to look again.
        self.reconsider: set[int] = set()
        self.locks: dict[int, asyncio.Lock] = {}
        self.served: dict[int, int] = {}
        # Requests whose decision needed its own operator question while
        # another question of the transfer was outstanding (a transfer asks
        # one at a time): once served they are never recorded as served, so
        # they ask the moment that question retires.
        self.held_behind: set[str] = set()
        # Per entered transfer: the earliest persisted ``retry_at`` of its
        # schedulable work that is not due yet. A deadline is a wake
        # condition of this cycle exactly like an opportunity.
        self.deadlines: dict[int, float] = {}
        # The current bootstrap round: the pathless transfers that were
        # runnable when it started and are still owed their one turn. ``None``
        # means no round is populated; membership never grows mid-round.
        self.round: set[int] | None = None
        self.changed: set[int] = set()
        self.failure: BaseException | None = None
        # Admitted QUALIFICATION units: a resolved request's evidence,
        # equivalence and canonical decision (``state='materializing'``) or an
        # interrupted attempt's reconciliation. They take no provider slot and
        # no fairness turn; their own per-transfer bound is their backpressure.
        self.qualifying: set[asyncio.Task] = set()
        # Request id -> the candidates its resolution unit handed to
        # qualification (``_hand_off_materialization``): the provider's own
        # in-memory answer, which may hold transient execution material the
        # durable result keeps only the fact of. Derivative only -- the
        # durable ``materializing`` state is the work; an entry is used solely
        # while it still names exactly the durable result's candidates, and
        # a cycle that ends drops it (the durable restart path remains).
        self.carried: dict[str, tuple] = {}
        # Provider fairness among a transfer's provider-I/O requests: the
        # provider group each slot-bound unit was admitted for, the admission
        # sequence at which each group last received a slot, and each
        # request's non-mutating group prediction for its current incarnation.
        self.provider_of: dict[asyncio.Task, str] = {}
        self.provider_turns: dict[str, int] = {}
        self.provider_hint: dict[str, tuple[tuple, str]] = {}

    def in_flight(self, transfer_id: int) -> int:
        return sum(owner == transfer_id for owner in self.units.values())

    def qualifying_of(self, transfer_id: int) -> int:
        return sum(self.units.get(task) == transfer_id for task in self.qualifying)


class _EvidenceAuth:
    """Binds one materialization decision to the authentication-input owner
    for the deciding request's OWN candidates (a peer's candidate never uses
    this lineage's material)."""

    __slots__ = ("engine", "transfer_id", "chain", "own", "record")

    def __init__(self, engine, transfer_id: int, chain: tuple[str, ...], candidates, record=None):
        self.engine = engine
        self.transfer_id = transfer_id
        self.chain = chain
        self.own = {str(candidate.id) for candidate in candidates}
        # The deciding request's own record: its request carries the row's
        # provenance (``TransferRequest.producer``), which a stored candidate's
        # ``refresh_request`` never does.
        self.record = record

    def owns(self, candidate) -> bool:
        return str(candidate.id) in self.own

    async def request_context(self):
        """The submission context core holds for this transfer
        (``transfers.request_context``), for the decision's samples."""
        return await self.engine._request_context(self.transfer_id)

    async def resolve(self, candidate, requirement):
        return await self.engine.inputs.resolve(self.transfer_id, self.chain, self.engine._requirement_scope(
            requirement, self.engine._input_scope(candidate)), requirement)

    async def settle(self, submitted, *, accepted: bool, requirement=None, candidate=None):
        """The challenged consumer established this material's validity. The
        broker settles it; an answer to a durable question moves that question
        at once (``_answered_evidence_outcome``). ``requirement``: what the
        transport asked for again when it refused the material. ``candidate``:
        the deciding request's own candidate whose access the acceptance
        proved -- its proven access is kept with it (``AccessProof``)."""
        proof = AccessProof(str(candidate.id), self.chain[0]) if accepted and candidate is not None else None
        if (not accepted and requirement is not None and candidate is not None and submitted.scope is not None
                and submitted.scope != self.engine._requirement_scope(requirement, self.engine._input_scope(candidate))):
            # Another authority asked (a server the address moved to): this
            # material was never offered there, so it proved nothing.
            await self.engine.inputs.release(submitted.token)
            await self.engine._answered_evidence_outcome(submitted, accepted=False, requirement=requirement)
            return None
        transition = await self.engine._settle_input(self.transfer_id, submitted.token, accepted=accepted,
                                                     proof=proof)
        await self.engine._answered_evidence_outcome(submitted, accepted=accepted, requirement=requirement)
        return transition

    async def proof_lease(self, candidate, requirement):
        """A proof-only lease for sampling a peer's candidate (never this
        lineage's material, never a handoff)."""
        scope = self.engine._input_scope(candidate)
        lease = await self.engine.inputs.lease_for_proof(scope, candidate.accepted_input_methods, requirement)
        if lease is not None:
            await self.engine.challenges.record(self.transfer_id, "proof_lease_used", scope.family)
        return lease

    async def material(self, candidate):
        """In-memory, sampleable execution material for a candidate whose
        durable form holds only the fact of transient material -- issued from
        its durable refresh identity by the one boundary that issues it for
        execution (``_issued_material``), never stored. ``None`` when nothing
        can issue it: no refresh identity, or a provider without the neutral
        refresh contract."""
        provider = self.engine.registry.providers.get(candidate.provider_id)
        if candidate.refresh_request is None or not isinstance(provider, CandidateRefresh):
            return None
        # Only this lineage's own candidate is issued with its submission's sign-in; a peer's never.
        # An own candidate refreshes the deciding record's request -- the same request, as core
        # loaded it with its row's provenance -- exactly as dispatch issues it
        # (``_executable_candidate``); a stored candidate's copy carries none.
        if self.owns(candidate):
            record = self.record
            own = (record.resolvable if record is not None and candidate.refresh_request == record.resolvable
                   else candidate.refresh_request)
            request = await self.engine._with_context(self.transfer_id, own)
        else:
            request = candidate.refresh_request
        return await self.engine._issued_material(candidate, request)

    async def end_proof_lease(self, submitted, *, rejected: bool):
        transition = await self.engine.inputs.end_proof_lease(submitted, rejected=rejected)
        if transition is not None:
            await self.engine.challenges.record(self.transfer_id, "proof_lease_rejected", transition[1])
        return transition


# Bound on one executor boundary-discovery answer (it may read source data).
BOUNDARY_DISCOVERY_SECONDS = 30.0


def _vacancy(folder: str) -> str | None:
    """A cheap look before a folder retirement's write transaction: ``"absent"``
    when nothing is there, ``"not_empty"`` when a real directory still holds
    anything -- the removal could only answer the same, so no transaction is
    spent on it (a retirement retried later costs nothing once its folder is
    gone or kept). ``None``: go and decide it, with every check, in the
    transaction (``filesystem.remove_empty_directory``)."""
    import stat as _stat

    try:
        facts = os.lstat(folder)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return None
    if not _stat.S_ISDIR(facts.st_mode):
        return None
    try:
        with os.scandir(folder) as entries:
            return "not_empty" if next(entries, None) is not None else None
    except OSError:
        return None


class TransferEngine:
    def __init__(self, repository: TransferRepository, registry: IntegrationRegistry, *,
                 download_root: str, policy: TransferPolicy | None = None, postprocessors=(), clock=time.time,
                 staged_input=None, material_sampler=None):
        self.repository = repository
        # The bounded content-sample definition for DownloadPulse's own local
        # material, given by composition: ``sampler(total, read)`` -> a neutral
        # sample. Fingerprint PRODUCTION stays outside the universal core
        # (core compares; it names no transport reader); without one,
        # completed-material reuse does not apply.
        self.material_sampler = material_sampler
        # The staged-input owner (``transfers.staged_input``): core stages a submitted payload
        # for a provider that reads staged input, and converges an executor's obsolete inline
        # input -- integrations are handed only a reader.
        self.staged_input = staged_input
        self.registry = registry
        self.canonical = CanonicalOwnership(repository, material_present=self._material_present,
                                            material_identity=self._material_identity,
                                            on_claimed=self._resume_for_new_claim)
        self.challenges = InputChallengeStore(clock=clock, on_retired=self._question_retired)
        self.inputs = EphemeralInputBroker(clock=clock)
        self.root = str(Path(download_root).resolve())
        self.policy = policy or TransferPolicy()
        self.postprocessors = tuple(postprocessors)
        self.clock = clock
        self._cycle_lock = asyncio.Lock()
        self._resolution_cycle_lock = asyncio.Lock()
        self._execution_cycle_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._paths_lock = asyncio.Lock()
        self._postprocess_lock = asyncio.Lock()
        self._resolution_slots = asyncio.Semaphore(max(1, self.policy.resolution_concurrency))
        self._resolution_cycle: _ResolutionCycle | None = None
        # Told the id of a transfer whose canonical candidate set a
        # materialization decision just committed, at once -- never at the
        # end of the resolution pass. The application's one targeted semantic
        # publisher sets it (``ApplicationService``); the engine publishes
        # nothing itself.
        self.candidate_publication = None
        # Weak-value lock maps: a caller holding/awaiting a lock keeps the strong
        # local reference that keeps its entry alive; once every holder/waiter
        # for a key is gone the entry is collected instead of retaining one
        # asyncio.Lock per transfer/cohort id for the life of the process. Never
        # delete-on-release: that can race with a concurrent waiter and hand out
        # two lock objects for the same active key.
        self._transfer_locks = WeakValueDictionary()
        self._execution_convergence_locks = WeakValueDictionary()
        # Engine-clock time of each current writer's last material checkpoint
        # (process memory only: after a restart the first observation of a
        # surviving writer is simply due).
        self._material_checkpoints: dict[str, float] = {}
        # Answered evidence questions whose continuation is in flight, by the
        # submitted material's token: ``(challenge, candidate)``. Process
        # memory only; the durable question stays the challenge store's.
        self._evidence_answers: dict[int, tuple] = {}
        # A question reissued (next generation) the moment its answer was
        # refused, by challenge id, until its decision either asks it again
        # or ends without needing it.
        self._evidence_reissued: dict[str, InputChallenge] = {}
        # Neutral evidence (never input) an answered evidence question's
        # authentication acquired, by request id (with its transfer), for that
        # request's next materialization decision: the proof is acquired once,
        # and the answer itself stays with the one broker. Process memory
        # only; a terminal transfer's entries go with its input.
        self._evidence_carried: dict[str, tuple[int, object]] = {}
        # Execution attempts THIS engine admitted natively (the executor
        # answered their start). A current-generation attempt that later
        # disappears is a failure of the selected execution path; a handle
        # this engine never admitted (reconciled after a restart) is not.
        # Process memory only: after a restart every surviving handle is history.
        self._admitted_executions: set[str] = set()
        # The earliest persisted readiness deadline the last resolution cycle
        # held (``None``: none): the scheduler's cadence wakes for it.
        self.resolution_deadline: float | None = None
        self._collection_affinity_locks = WeakValueDictionary()
        self._cohort_locks = WeakValueDictionary()
        # (transfer, source) -> the lock sibling authentication boundaries on
        # one source take turns on (``_authentication_boundary``).
        self._boundary_locks = WeakValueDictionary()
        self.dispatch_permitted = True
        # Positive, execution-layer-owned evidence (DP 1.0.12 recovery
        # leveling, Section 9) that the REAL _dispatch() reached the capacity
        # admission gate for this artifact -- having already passed target
        # validation, candidate expiry, existing-payload, executor.prepare()
        # (no InputRequirement), and storage/pause admission via actual code
        # execution, not a presentation-side reconstruction of those gates --
        # and was rejected there. Reset once per reconcile_executions() cycle
        # (see reconcile_executions below) and populated only at the one real
        # capacity check in _dispatch() below; never persisted, never another
        # recovery lifecycle. Presentation only ever reads this set; it never
        # decides independently that capacity is the blocker.
        self._capacity_only_blocked: set[int] = set()
        # The queue rank -- ``(-priority, id)`` -- of the highest-ranked
        # transfer the real capacity check made wait in this pass (reset with
        # ``_capacity_only_blocked``). A slot that frees later in the same pass
        # is that transfer's turn: no lower-ranked transfer takes it first.
        self._waiting_rank: tuple[int, int] | None = None
        # The writers the real capacity check selected in this pass to yield
        # their slots to an operator-promoted transfer it proved waits for one
        # (``_displace_for``), by attempt id; reset with the two above. The
        # queue walk reaches each later in the same pass, where the native
        # control owner re-checks the promoted transfer before interrupting.
        self._yielding: dict[str, dict] = {}
        # The promoted transfers that check found waiting only on restarts
        # the operator has not confirmed, with those attempts; reset with
        # ``_capacity_only_blocked`` and read the same way, by presentation.
        self._restart_consent: dict[int, frozenset[str]] = {}
        # Aggregate counts of the reconcile_executions() pass in progress, for
        # its one diagnostic summary line; ``None`` between passes.
        self._pass_counts: collections.Counter | None = None
        # The one core owner of executor runtime limits (the global download
        # bandwidth, allocated across reserved executors from their demand),
        # on the throughput meter's clock.
        self.runtime = ExecutionRuntimeCoordinator(lambda: self.registry, repository,
                                                   clock=lambda: self.throughput.clock())
        # The one core owner of download throughput, per execution and
        # aggregate: fed every acquiring execution's byte counter by each
        # complete observation pass -- the reconcile cycle and, between cycles,
        # ``sample_throughput`` -- so a retired execution leaves no rate behind.
        self.throughput = ExecutionThroughputMeter()
        # How the estimate is shown (``acquisition_etas``): its one presentation
        # state, ephemeral and per transfer.
        self.eta_presentation = EtaPresentation()
        # The sustained peak last written to its durable record.
        self._persisted_sustained_peak = 0
        # Succeeded executions awaiting their stability-delayed verification,
        # and the one tracked verification task per attempt (``_verify_pending``).
        self._pending_verifications: dict[str, tuple] = {}
        self._verifications: dict[str, asyncio.Future] = {}
        # Executors whose acquisition gate global pause has confirmed engaged.
        self._acquisition_gated: set[str] = set()

    async def initialize(self):
        await self.repository.initialize()
        await self.canonical.initialize()
        await self.challenges.initialize()
        self.throughput.sustained_peak = await self.repository.throughput_sustained_peak()
        self._persisted_sustained_peak = self.throughput.sustained_peak or 0

    def configure_policy(self, policy):
        """Called only after application admission has drained active work."""
        self.policy = policy
        self._resolution_slots = asyncio.Semaphore(max(1, policy.resolution_concurrency))

    def configure_runtime_limits(self, max_download_bytes_per_second: int) -> None:
        """Inject the canonical global runtime limit into its core owner."""
        self.runtime.configure(max_download_bytes_per_second)

    async def converge_runtime_limits(self):
        """Converge executor ceilings to the configured global limit; neutral status."""
        async with self._dispatch_lock:
            return await self.runtime.converge()

    def _candidate_past_expiry(self, candidate) -> bool:
        """The one candidate-expiry gate every dispatch path (and the waiting-work fact) reads."""
        return candidate.expires_at is not None and candidate.expires_at <= self.clock()

    async def executors_with_observed_work(self) -> frozenset[str]:
        """The executor identities whose runtime the reconcile pass observes
        work through (``OBSERVED_EXECUTION_STATES``) -- a superset of durable
        live work: a succeeded attempt still ``verifying`` among it."""
        identities = set()
        for transfer in await self.repository.active():
            for artifact in await self.repository.artifacts(transfer.id):
                if artifact.execution is not None and artifact.state in OBSERVED_EXECUTION_STATES:
                    identities.add(str(artifact.execution.executor_id))
        return frozenset(identities)

    async def _live(self, transfer_id: int, *, admission=False) -> bool:
        transfer = await self.repository.get(transfer_id)
        if not transfer or transfer.state in {TransferState.DELETED, TransferState.COMPLETED, TransferState.CONSOLIDATED, TransferState.CANCELLED}:
            return False
        return not admission or (not transfer.paused and not await self.repository.globally_paused())

    @staticmethod
    def _error(category, stage, *, domain=Domain.INTERNAL, retryability=Retryability.UNKNOWN):
        return NormalizedError(domain, category, stage, retryability=retryability)

    @classmethod
    def _authoritative_provider_result(cls, provider_id: str, result: ResolutionResult, *,
                                       request_kind: str, lan_host: str = "",
                                       identification: bool = False) -> ResolutionResult:
        """Validate and stamp provider output with the selected route identity
        and the canonical request class each candidate was resolved for.

        ``identification`` is core's classification of this answer (only
        ``engine._identification`` gives it): ``ResolutionResult.identification``
        is stamped from it here and from nothing else. A provider that sets the
        flag itself returned an invalid answer, refused like any other
        (``INVALID_ADAPTER_RESPONSE``) -- never reset and accepted, so a misuse
        is seen; a provider's identification capability or facts are no such flag.

        Also the ONE writer of ``private_network_grant``: a candidate carries it
        only when the request lineage holds the operator's local-network consent
        for ``lan_host`` AND the candidate is that source itself -- a direct
        delivery whose every endpoint names exactly that host. Whatever a
        provider put there is overwritten, so no provider-returned or
        redirected endpoint ever inherits a private-LAN permission."""
        if not isinstance(result, ResolutionResult) or result.identification:
            raise TransferError(cls._error(
                Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION, domain=Domain.PROVIDER,
                retryability=Retryability.NEVER,
            ))

        def authoritative_resource(value):
            if value is None:
                return None
            if value.provider_id and value.provider_id != provider_id:
                raise TransferError(cls._error(
                    Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION, domain=Domain.PROVIDER,
                    retryability=Retryability.NEVER,
                ))
            return value if value.provider_id == provider_id else replace(value, provider_id=provider_id)

        candidates = []
        for candidate in result.candidates:
            if not isinstance(candidate, TransferCandidate):
                raise TransferError(cls._error(
                    Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION, domain=Domain.PROVIDER,
                    retryability=Retryability.NEVER,
                ))
            if candidate.provider_id and candidate.provider_id != provider_id:
                raise TransferError(cls._error(
                    Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION, domain=Domain.PROVIDER,
                    retryability=Retryability.NEVER,
                ))
            candidates.append(replace(
                candidate, provider_id=provider_id, resource=authoritative_resource(candidate.resource),
                request_kind=str(request_kind), private_network_grant=cls._lan_granted(candidate, lan_host),
                # The context core handed this call (transfers.request_context) never outlives it:
                # a provider that keeps the request it was given gets it back without.
                refresh_request=cls._without_context(candidate.refresh_request),
            ))

        observation = result.observation
        if observation is not None:
            observation = replace(observation, resource=authoritative_resource(observation.resource))
        discovery = result.discovery
        if discovery is not None and getattr(discovery, "alternate", None) is not None:
            discovery = replace(discovery, alternate=cls._without_context(discovery.alternate))
        return replace(result, candidates=tuple(candidates), observation=observation, discovery=discovery,
                       identification=bool(identification))

    @staticmethod
    def _without_context(request):
        """``request`` without the call-scoped facts core attached for one call
        (its submission context, the speculative flag, its local-network permission,
        the resource a member was produced from), and without any provenance
        (``producer``): only core's row loaders supply that, never a provider's answer."""
        if isinstance(request, TransferRequest) and (request.context or request.speculative
                                                     or request.local_network_permitted
                                                     or request.produced_from is not None
                                                     or request.producer):
            return replace(request, context=None, speculative=False, local_network_permitted=False,
                           produced_from=None, producer="")
        return request

    @staticmethod
    def _lan_granted(candidate: TransferCandidate, lan_host: str) -> bool:
        return bool(lan_host) and candidate.delivery == DeliveryKind.DIRECT and bool(candidate.endpoints) and all(
            direct_link_host(endpoint.address) == lan_host for endpoint in candidate.endpoints)

    async def _resume_for_new_claim(self, owner_id: int, claimant_id: int) -> None:
        """A later transfer's claim on an exact object another transfer is already
        acquiring has committed (``CanonicalOwnership.on_claimed``). One object is
        never acquired twice, and never left parked while someone wants it: an
        operator-paused owner is resumed -- its material continues from where it
        stopped. When the claim is another account's, the owner's own account
        paused it, so the journal records on the owner that another account's
        request resumed it (provenance; the people can settle it between them).
        A global pause, or an external client's advisory hold (its own protocol),
        is left as it is: the claimant waits on the one acquisition, never a second."""
        if int(owner_id) == int(claimant_id):
            return
        try:
            owner = await self.repository.get(int(owner_id))
            if owner is None or owner.state != TransferState.PAUSED or await self.repository.globally_paused():
                return
            reader = getattr(self.repository, "pause_hold", None)
            hold = await reader(int(owner_id)) if reader is not None else None
            if hold is not None and hold.get("holder"):
                return
            owners = {row.get("account_id") for row in await self.repository.own_demand(int(owner_id))}
            claimants = {row.get("account_id") for row in await self.repository.own_demand(int(claimant_id))}
            other = bool(claimants - owners)
            await self.resume(int(owner_id))
            from db.event_journal import record_now
            from transfers import journal_events as je
            await record_now(je.consolidation(
                "resumed_for_other_account" if other else "resumed_for_claim", transfer_id=int(owner_id),
                related_transfer_id=int(claimant_id),
                detail=f"Transfer {int(claimant_id)} requested the same file"))
        except Exception:  # noqa: BLE001 - the claim stands; the next attachment or the operator resumes
            logger.warning("Resuming transfer %s for a new claim failed", owner_id, exc_info=True)

    @staticmethod
    async def _request_context(transfer_id: int | None) -> RequestContext | None:
        """The submission context core holds for ``transfer_id``
        (``transfers.request_context``), for an execution request; else None."""
        return await request_contexts.for_transfer(transfer_id)

    async def _with_context(self, transfer_id: int | None, request, provider=None, *, record=None):
        """``request`` as core hands it to a provider: carrying its transfer's
        submission context when core holds one (``transfers.request_context``),
        the local-network permission in force for this call
        (``TransferRequest.local_network_permitted``), and -- for a provider that reads staged input
        (``staged_request_kinds``) -- an inline payload staged by core first,
        so no integration ever stages anything. Given the ``record`` the request
        is resolved for, a member handed to the integration that produced it
        also carries its parent's durable resource (``produced_from``,
        ``_produced_from``). The record's own request is
        never changed: both live only on this in-memory copy (the staged
        object is referenced by what the provider returns, else reclaimed by
        the owner's sweep)."""
        if not isinstance(request, TransferRequest):
            return request
        if (provider is not None and isinstance(request.payload, (bytes, bytearray, str))
                and request.kind in getattr(provider, "staged_request_kinds", frozenset())):
            if self.staged_input is None:
                raise TransferError(self._error(Category.INVALID_REQUEST, Stage.RESOLUTION, domain=Domain.REQUEST,
                                                retryability=Retryability.NEVER))
            try:
                inline = request.payload
                inline = inline.encode("utf-8", "strict") if isinstance(inline, str) else bytes(inline)
                request = replace(request, payload=self.staged_input.stage_bytes(inline))
            except (StagedInputError, UnicodeEncodeError) as exc:
                raise TransferError(self._error(Category.INVALID_REQUEST, Stage.RESOLUTION, domain=Domain.REQUEST,
                                                retryability=Retryability.NEVER)) from exc
        context = await self._request_context(transfer_id)
        # The local-network permission for this one call, always decided here: what
        # admission consented to, only while the operator's Local Network Connections
        # policy is on now -- whatever the copy it was given said.
        permitted = bool(request.local_network_consent and self.policy.private_lan_connections)
        call = {"context": context} if context else {}
        if permitted != request.local_network_permitted:
            call["local_network_permitted"] = permitted
        # The resource a member was produced from, for the one integration that
        # produced it (``TransferRequest.producer``) and only from core's own
        # durable parent binding -- whatever the copy it was given said.
        produced_from = await self._produced_from(record, request, provider)
        if produced_from is not request.produced_from:
            call["produced_from"] = produced_from
        return replace(request, **call) if call else request

    async def _produced_from(self, record, request: TransferRequest, provider):
        """The durable resource of ``record``'s parent request when ``request``
        is a member ``provider`` itself produced (``TransferRequest.producer``)
        and that resource is ``provider``'s own; ``None`` otherwise -- a root,
        a submission, another integration's member, or a member whose parent
        holds no resource of the producer's. Provider-neutral: core compares
        integration identities only and never reads the resource's context."""
        if (record is None or getattr(record, "parent_id", None) is None or provider is None
                or not request.producer or request.producer != provider.descriptor.id):
            return None
        resource = await self.repository.request_resource(record.parent_id)
        if resource is None or resource.provider_id != provider.descriptor.id:
            return None
        return resource

    async def _start_converged(self, executor, request: ExecutionRequest, handle, start):
        """Start ``request`` through ``start`` once its input is canonical
        (``_canonical_input``); a convergence core refuses is this start's FAILED
        observation, exactly as the executor's own refusal to start would be."""
        try:
            ready = await self._canonical_input(executor, request)
        except TransferError as exc:
            return ExecutionObservation(handle, ExecutionState.FAILED, error=exc.error)
        return await start(ready)

    async def _canonical_input(self, executor, request: ExecutionRequest) -> ExecutionRequest:
        """``request`` with its selected candidate's OBSOLETE inline input (an earlier
        release's representation, ``ExecutorCapabilities.obsolete_inline_input``)
        converged ONCE by core to a staged reference, durably, before the executor
        starts: decode, stage, verify, then the repository's atomic compare-and-swap
        of both durable copies (``converge_staged_input``). The executor only ever
        reads a staged reference; nothing else is changed."""
        declared = getattr(getattr(executor, "capabilities", None), "obsolete_inline_input", None)
        candidate = request.work.subject.candidate
        context = dict(candidate.context or {})
        if not declared or declared[1] in context or declared[0] not in context:
            return request
        obsolete, staged_key = declared

        def refused(category, retryability, diagnostic):
            return TransferError(NormalizedError(Domain.REQUEST if category == Category.INVALID_REQUEST else
                                                 Domain.EXECUTOR, category, Stage.QUEUE, retryability=retryability,
                                                 integration_id=executor.descriptor.id, diagnostic=diagnostic))
        try:
            payload = base64.b64decode(str(context[obsolete]), validate=True)
        except (ValueError, TypeError):
            raise refused(Category.INVALID_REQUEST, Retryability.NEVER, "submitted input is not valid base64") from None
        if not payload:
            raise refused(Category.INVALID_REQUEST, Retryability.NEVER, "submitted input is empty")
        if self.staged_input is None:
            raise refused(Category.EXECUTOR_UNAVAILABLE, Retryability.BACKOFF, "staged input unavailable")
        try:
            staged = self.staged_input.stage_bytes(payload)
            self.staged_input.verify(staged)
        except (StagedInputError, OSError) as exc:
            raise refused(Category.EXECUTOR_UNAVAILABLE, Retryability.BACKOFF, type(exc).__name__) from exc
        try:
            outcome, proven = await self.repository.converge_staged_input(
                request.attempt_id, staged_context=staged.as_context(), context_key=staged_key,
                retire_context_keys=(obsolete,))
        except Exception as exc:
            raise refused(Category.EXECUTOR_UNAVAILABLE, Retryability.BACKOFF, type(exc).__name__) from exc
        if outcome == "mismatch":
            # The two durable copies disagree: corruption, and no authority to pick one.
            raise refused(Category.INVALID_REQUEST, Retryability.NEVER, "submitted input copies disagree")
        if outcome not in ("converged", "already") or proven is None:
            raise refused(Category.EXECUTOR_UNAVAILABLE, Retryability.BACKOFF, f"input convergence: {outcome}")
        context.pop(obsolete, None)
        context[staged_key] = dict(proven)
        work = request.work
        return replace(request, work=replace(work, subject=replace(work.subject,
                                                                   candidate=replace(candidate, context=context))))

    async def _consented_lan_host(self, record: RequestRecord) -> str:
        """The host the operator explicitly submitted, with local-network
        consent, at the root of ``record``'s lineage ('' when there is none)."""
        records = {item.id: item for item in await self.repository.requests(record.transfer_id)}
        current, seen = records.get(record.id, record), set()
        while current.parent_id and current.parent_id in records and current.id not in seen:
            seen.add(current.id)
            current = records[current.parent_id]
        if not current.request.local_network_consent:
            return ""
        return direct_link_host(current.request.payload)

    async def submit(self, requests: tuple[TransferRequest, ...], *, name="", source="manual", priority=None, independent=True, deduplicate=True,
                     alternative_groups: tuple[int | None, ...] | None = None, demand=None,
                     observed=None):
        """Admit a submission. An independent submission of an object whose
        earlier lifecycle is terminal is a NEW lineage (``repository.admit``):
        it never reopens that history, inherits nothing of its routes,
        candidates, resources or executions, and reaches the earlier material
        only as ordinary canonical equivalence -- which satisfies it from that
        material only while the material is currently present
        (``CanonicalOwnership.equivalence_targets``). Unrelated completed
        material satisfies a standalone object only when it is proven by
        content to be that object (``cohorts._reuse_completed_material``).
        ``independent=False`` is
        an observation of an existing resource (inventory), never a request
        for new work."""
        if not requests or len(requests) > 100 or any(not isinstance(item, TransferRequest) or not item.kind or not item.payload for item in requests):
            raise TransferError(self._error(Category.INVALID_REQUEST, Stage.SUBMISSION, domain=Domain.REQUEST, retryability=Retryability.NEVER))
        # ``alternative_groups``: one entry per request, the explicit
        # alternative-source group it belongs to (``None`` for an ordinary
        # request) -- see ``TransferRepository.admit``.
        if alternative_groups is not None and len(alternative_groups) != len(requests):
            raise TransferError(self._error(Category.INVALID_REQUEST, Stage.SUBMISSION, domain=Domain.REQUEST, retryability=Retryability.NEVER))
        # The admission boundary: credentials a resource carries are split out
        # as USER_SUPPLIED material before anything is persisted, so only the
        # sanitized resource is ever durable -- and the repository records
        # which requests are exactly the resource as received.
        split = [split_user_supplied(item.payload) for item in requests]
        requests = tuple(replace(item, payload=payload) if values else item
                         for item, (payload, values) in zip(requests, split))
        transfer, created = await self.repository.admit(requests, name=safe_name(name or requests[0].name or "Transfer"), source=source, priority=priority, deduplicate=deduplicate,
                                                        independent=independent, demand=demand,
                                                        observed=observed,
                                                        verbatim=tuple(not values for _payload, values in split),
                                                        **({"alternative_groups": alternative_groups} if alternative_groups else {}))
        if created and any(values for _payload, values in split):
            # An independent submission never joins another lineage's material,
            # so material is admitted only with the transfer it created.
            roots = [record for record in await self.repository.requests(transfer.id) if record.parent_id is None]
            for record, (_payload, values) in zip(roots, split):
                if values:
                    await self._admit_supplied(transfer.id, record.id, record.request.payload, values)
        if await self.repository.globally_paused():
            await self.repository.state(transfer.id, TransferState.PAUSED)
        # A running resolution cycle reassesses at once; it never makes a new
        # transfer wait for previously admitted work to drain.
        self._resolution_opportunity(transfer.id)
        return await self.repository.get(transfer.id)

    async def tick(self):
        """One bounded scheduling/reconciliation cycle; retry delays never sleep a lock."""
        async with self._cycle_lock:
            await self.resolve_pending()
            await self.reconcile_executions()
            await self.process_postprocessors()

    async def resolve_pending(self):
        """Provider cadence can run independently of fast execution observation.

        One cycle admits resolution work a single fair unit at a time and
        reassesses current durable truth at every admission boundary (a
        provider slot was released, an admitted unit finished, or
        ``_resolution_opportunity`` reported a durable mutation: a submission,
        an operator requeue, an unpause) -- never a whole request set up
        front. A cycle boundary is an implementation detail, never latency
        policy: work that becomes runnable while the cycle runs is this
        cycle's work. Work already in flight is never preempted or admitted
        twice; ``_resolution_slots`` alone bounds provider I/O, and no lock of
        this scheduler is held while admitted work runs.

        Returns the exact set of transfer ids whose canonical selected-manifest
        commitment changed THIS cycle (empty when none did), so a caller can
        target the existing semantic publication at exactly those transfers
        instead of discovering the change indirectly or publishing everything.
        """
        async with self._resolution_cycle_lock:
            await self._cleanup_pending()
            await self.settle_withdrawn_demand()
            # Core's own: a submission context whose transfer has ended is released here,
            # whichever edge registered it (transfers.request_context).
            await request_contexts.settle()
            cycle = self._resolution_cycle = _ResolutionCycle()
            try:
                while cycle.failure is None:
                    cycle.opportunity.clear()
                    while await self._admit_resolution_unit(cycle):
                        pass
                    if cycle.opportunity.is_set():
                        continue
                    if not cycle.units:
                        break
                    await self._next_resolution_boundary(cycle)
            finally:
                self._resolution_cycle = None
                self.resolution_deadline = min(cycle.deadlines.values(), default=None)
                await self._drain_resolution_units(cycle)
            if cycle.failure is not None:
                raise cycle.failure
        # Pending provider choices are decided by the cycle that lands their
        # provider's copies: committed, superseded or failed from durable truth.
        decided = await provider_choice.reconcile(self)
        return frozenset(set(cycle.changed) | decided)

    async def _next_resolution_boundary(self, cycle: _ResolutionCycle) -> None:
        """Wait for the cycle's next admission boundary: an opportunity, or the
        earliest persisted readiness deadline of the work it holds.

        A ``retry_at`` is a real wake condition: when it passes, the transfer
        it belongs to is re-entered from current durable truth -- never by
        polling, never by one sleeper per request, never by another scheduler."""
        deadline = min(cycle.deadlines.values(), default=None)
        if deadline is None:
            await cycle.opportunity.wait()
            return
        try:
            await asyncio.wait_for(cycle.opportunity.wait(),
                                   timeout=max(_DEADLINE_RESOLUTION_SECONDS, deadline - self.clock()))
        except TimeoutError:
            now = self.clock()
            due = [transfer_id for transfer_id, at in cycle.deadlines.items() if at <= now]
            for transfer_id in due:
                del cycle.deadlines[transfer_id]
            cycle.reconsider.update(due)

    def _resolution_opportunity(self, *transfer_ids: int) -> None:
        """The one scheduler wake: canonical resolution work may be runnable
        now, so a running cycle reassesses at once.

        A caller names the transfers whose durable state it just changed (a
        submission, an operator requeue, an unpause). The cycle re-enters
        those from current truth at its next admission boundary; it forgets
        only its cached view of them, never what it already admitted
        (``_ResolutionCycle.admitted``). The caller decides nothing else:
        priority, fairness and capacity stay with the scheduler.
        """
        cycle = self._resolution_cycle
        if cycle is not None:
            cycle.reconsider.update(transfer_ids)
            cycle.opportunity.set()

    async def _question_retired(self, transfer_id: int) -> None:
        """The transfer's outstanding question retired (the input challenge
        owner removed it: accepted, cleared, stale). Whatever was held behind
        that one question -- resolutions held unasked, decisions that needed
        their own question -- may ask now: the running cycle re-enters the
        transfer at once, through its question gate (``_resolution_work``)."""
        self._resolution_opportunity(transfer_id)

    async def _resolution_live(self, transfer_id: int) -> bool:
        """Whether the resolution scheduler serves ``transfer_id`` now: a live,
        unpaused transfer -- or a SETTLED contributor whose unverified
        association still owes the equivalence owner a reconsideration
        (``CanonicalOwnership.reconsidering``). That is proof work only: the
        contributor itself is never reopened to obtain it."""
        if await self._live(transfer_id, admission=True):
            return True
        transfer = await self.repository.get(transfer_id)
        return (transfer is not None and transfer.state == TransferState.CONSOLIDATED
                and not await self.repository.globally_paused()
                and transfer_id in await self.canonical.reconsidering())

    async def _resolution_population(self):
        """Every transfer this scheduler may have work for: the active ones,
        then the settled contributors that still owe association reconsideration."""
        active = await self.repository.active()
        known = {transfer.id for transfer in active}
        settled = [transfer for transfer in [await self.repository.get(transfer_id)
                                             for transfer_id in await self.canonical.reconsidering()]
                   if transfer is not None and transfer.id not in known]
        return (*active, *settled)

    def _resolution_slot_released(self) -> None:
        """The calling admitted unit no longer claims provider-resolution
        capacity (it left the slot, or never needs one); its remaining
        post-resolution work must not keep that capacity from other work."""
        cycle = self._resolution_cycle
        if cycle is not None:
            task = asyncio.current_task()
            cycle.slot_bound.discard(task)
            cycle.provider_of.pop(task, None)
            cycle.opportunity.set()

    @asynccontextmanager
    async def _resolution_slot(self):
        """The one way provider-resolution I/O takes ``_resolution_slots``."""
        try:
            async with self._resolution_slots:
                yield
        finally:
            self._resolution_slot_released()

    def _resolution_ready(self, record: RequestRecord) -> bool:
        return record.state in _SCHEDULABLE_REQUEST_STATES and record.retry_at <= self.clock()

    async def _has_viable_path(self, transfer_id: int) -> bool:
        """The one bootstrap-critical vs enrichment classification.

        Derived from current canonical artifact/candidate/execution facts on
        every call and never stored: a transfer is ENRICHMENT once any of its
        artifacts is materialized, is held by a live execution attempt, or is
        queued and dispatchable right now through its selected candidate, an
        eligible executor and the canonical materialization authorization.
        Everything else -- no artifact, HOLD/STALE, no eligible executor, a
        recovery wait, an error -- is still BOOTSTRAP-CRITICAL.
        """
        now = self.clock()
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.state == "completed":
                return True
            if artifact.execution is not None:
                if artifact.state in {"queued", "downloading", "verifying"}:
                    return True
                continue
            if (artifact.state != "queued" or artifact.retry_at > now
                    or not 0 <= artifact.selected < len(artifact.candidates)
                    or not self.registry.claimants(ExecutionSubject.of(artifact.candidates[artifact.selected]))):
                continue
            admission = await self.repository.materialization_authorization(artifact)
            if admission.kind == MaterializationAdmissionKind.PROCEED:
                return True
        return False

    @staticmethod
    def _resolution_incarnation(record: RequestRecord) -> tuple:
        """The durable facts every requeue rewrites; derived, never stored."""
        return record.state, record.attempts, record.retry_at, record.error

    async def _resolution_census(self, cycle: _ResolutionCycle, transfer_id: int, *, served: str | None = None) -> None:
        """Rebuild this transfer's unserved schedulable requests from current
        durable truth -- the only place the cycle learns of a request created
        or requeued after the transfer entered it.

        ``served`` is the request whose admitted unit is finishing: its
        current incarnation is recorded as served. That unit still runs under
        the transfer lock the cycle holds, so an operator requeue -- which
        takes the same lock -- always lands after the record and is seen as
        the new incarnation it is.
        """
        remaining = []
        for record in await self.repository.requests(transfer_id):
            incarnation = self._resolution_incarnation(record)
            if record.id == served and record.id in cycle.held_behind:
                # Its decision waits for its own question behind another one:
                # not served. The transfer is re-entered through its question
                # gate, which admits it again once that question retires.
                cycle.held_behind.discard(record.id)
                cycle.admitted.pop(record.id, None)
                cycle.reconsider.add(transfer_id)
            elif record.id == served and record.id in cycle.carried and record.state == "materializing":
                # Its resolution unit handed the durable result to
                # qualification: the decision is this cycle's work now, under
                # the qualification bound, never "already served".
                cycle.admitted.pop(record.id, None)
                remaining.append(record)
            elif record.id == served and record.state in _SCHEDULABLE_REQUEST_STATES and record.retry_at > self.clock():
                # Served, and its next turn is a persisted future deadline
                # (a backoff, a proof retry, a reconsideration): it is this
                # cycle's work again at that deadline, never before it.
                cycle.admitted.pop(record.id, None)
                remaining.append(record)
            elif record.id == served:
                cycle.admitted[record.id] = incarnation
            elif record.state in _SCHEDULABLE_REQUEST_STATES and (
                    record.id not in cycle.admitted or cycle.admitted[record.id] not in (None, incarnation)):
                remaining.append(record)
        cycle.remaining[transfer_id] = remaining

    async def _resolution_work(self, cycle: _ResolutionCycle, transfer, capacity: int, *, provider_open: bool = True):
        """This transfer's next admissible unit right now, and its lane.

        Two budgets, never one: PROVIDER work (a request that asks a provider
        to resolve, ``_PROVIDER_IO_REQUEST_STATES``) is admitted only while a
        provider slot is free (``provider_open``) and, among the transfer's
        ready provider work, fairly by provider group
        (``_fair_provider_request``); QUALIFICATION work (a resolved request's
        decision, an interrupted attempt) takes no provider slot and is
        admitted while the transfer has fewer than ``capacity`` qualification
        units -- so evidence or a cohort decision that waits never holds the
        budget that admits provider I/O, and provider I/O never waits for it.
        Returns ``(work, qualification)`` or ``None``.

        Liveness and the input challenge are read when the transfer enters
        the cycle, and again only when ``_resolution_opportunity`` names it;
        its request census is also retaken whenever its admitted work
        finishes. Readiness is re-evaluated against the clock at every
        boundary, and the admitted request is re-read before it runs.
        """
        if transfer.id in cycle.reconsider:
            cycle.reconsider.discard(transfer.id)
            cycle.retired.discard(transfer.id)
            cycle.remaining.pop(transfer.id, None)
        if transfer.id in cycle.retired:
            return None
        in_flight = cycle.in_flight(transfer.id)
        qualifying = cycle.qualifying_of(transfer.id)
        # Each lane is bounded on its own: at most one concurrency width of
        # qualification units, and provider units that never park one
        # coroutine per request -- a large multilink's resolved backlog waits
        # as durable ``materializing`` rows, not as tasks.
        provider_open = provider_open and in_flight - qualifying < 2 * capacity
        qualification_open = qualifying < capacity
        if not provider_open and not qualification_open:
            return None
        if not in_flight and self._transfer_locks.setdefault(transfer.id, asyncio.Lock()).locked():
            return None
        if transfer.id not in cycle.remaining:
            if not await self._resolution_live(transfer.id):
                cycle.retired.add(transfer.id)
                return None
            challenge = await self.challenges.current(transfer.id)
            if challenge is None:
                # Resolutions held unasked behind a question that has retired
                # return to ordinary resolution: each asks its own if needed.
                await self.challenges.release_provider_holds(transfer.id)
            if challenge:
                # A challenged transfer resolves nothing else this cycle. Its
                # provider- or evidence-origin continuation is admitted once
                # an answer is actually pending -- also beside the transfer's
                # own in-flight work: the answer is authenticated at once, and
                # the decision it continues is serialized by the ordinary
                # cohort lock. An unanswered question admits nothing.
                if (challenge.origin in {InputOrigin.PROVIDER, InputOrigin.EVIDENCE}
                        and challenge.id not in cycle.admitted and await self.inputs.has(challenge)):
                    # An answered question continues through a provider slot:
                    # while none is free it waits, never retired for it.
                    return (challenge, False) if provider_open else None
                if not in_flight:
                    cycle.retired.add(transfer.id)
                return None
            await self._resolution_census(cycle, transfer.id)
        now = self.clock()
        pending = []
        ready = []
        for record in cycle.remaining[transfer.id]:
            if self._resolution_ready(record):
                ready.append(record)
            elif record.state in _SCHEDULABLE_REQUEST_STATES and record.retry_at > now:
                pending.append(record.retry_at)
        # Work that is not due yet is still this cycle's: its deadline wakes it.
        if ready:
            cycle.deadlines.pop(transfer.id, None)
        elif pending:
            cycle.deadlines[transfer.id] = min(pending)
        else:
            cycle.deadlines.pop(transfer.id, None)
        if qualification_open:
            for record in ready:
                if record.state not in _PROVIDER_IO_REQUEST_STATES:
                    return record, True
        if provider_open:
            requests = [record for record in ready if record.state in _PROVIDER_IO_REQUEST_STATES]
            if requests:
                return await self._fair_provider_request(cycle, requests), False
        if not ready and not in_flight:
            cycle.retired.add(transfer.id)
        return None

    async def _resolution_provider_group(self, record: RequestRecord) -> str:
        """The provider group a provider-I/O request will resolve through, as
        far as current durable truth tells WITHOUT deciding anything: no route
        is recorded, no provider is asked. Answered by the composition that
        owns routing (``transfers.engine``); a composition without it, like
        any failure to tell, is the one shared group ``""``
        (``_cached_provider_group``)."""
        raise NotImplementedError("_resolution_provider_group is implemented by transfers.engine.TransferEngine")

    async def _fair_provider_request(self, cycle: _ResolutionCycle, requests: list[RequestRecord]) -> RequestRecord:
        """Among one transfer's ready provider-I/O requests, the one whose
        provider group holds the fewest provider slots now, then the group
        least recently given one, then census order.

        This is a choice at an admission boundary only: it never preempts a
        call in progress or frees a slot a slow provider occupies, and it
        never leaves a slot idle -- some ready request is always chosen. The
        transfer's own selection (priority, bootstrap rounds, turns) was made
        before; this only decides WHICH of its requests takes the slot."""
        if len(requests) == 1:
            return requests[0]
        active = collections.Counter(cycle.provider_of[task] for task in cycle.slot_bound if task in cycle.provider_of)
        best = None
        for index, record in enumerate(requests):
            group = await self._cached_provider_group(cycle, record)
            key = (active[group], cycle.provider_turns.get(group, 0), index)
            if best is None or key < best[0]:
                best = (key, record)
        return best[1]

    async def _cached_provider_group(self, cycle: _ResolutionCycle, record: RequestRecord) -> str:
        """``_resolution_provider_group`` once per request incarnation per cycle."""
        incarnation = self._resolution_incarnation(record)
        cached = cycle.provider_hint.get(record.id)
        if cached is not None and cached[0] == incarnation:
            return cached[1]
        try:
            group = str(await self._resolution_provider_group(record) or "")
        except Exception as exc:
            logger.debug("resolution provider group unknown: %s", type(exc).__name__)
            group = ""
        cycle.provider_hint[record.id] = (incarnation, group)
        return group

    async def _fair_resolution_choice(self, cycle: _ResolutionCycle, runnable):
        """Explicit priority, then bootstrap-critical before enrichment, then
        the least recently served transfer.

        Bootstrap preference is a turn, not ownership. A bootstrap round's
        membership is fixed when it starts -- the pathless transfers runnable
        at that boundary, from current truth -- and each member is owed one
        turn. A pathless transfer that appears later never extends the round
        in progress; it joins the next one. Once the members are served, one
        enrichment opportunity is granted if any is runnable, and the next
        round starts from current truth (at once, when there is no enrichment:
        no capacity is ever left idle). Enrichment therefore receives a
        bounded opportunity however long pathless transfers keep arriving,
        while a new pathless transfer that meets no populated round is next.
        """
        top = max(transfer.priority for transfer, _work in runnable)
        tier = [item for item in runnable if item[0].priority == top]
        if len(tier) == 1:
            choice = tier[0]
            if not cycle.round:
                # Uncontended work is whatever turn an already-served round
                # still owed; the next contended boundary starts a new round.
                cycle.round = None
        else:
            pathless = {item[0].id for item in tier if not await self._has_viable_path(item[0].id)}
            if cycle.round is None:
                cycle.round = set(pathless)
            pool = [item for item in tier if item[0].id in cycle.round & pathless]
            if not pool:
                pool = [item for item in tier if item[0].id not in pathless]
                cycle.round = None if pool else set(pathless)
                pool = pool or tier
            choice = min(pool, key=lambda item: cycle.served.get(item[0].id, 0))
        if cycle.round is not None:
            cycle.round.discard(choice[0].id)
        return choice

    async def _admit_resolution_unit(self, cycle: _ResolutionCycle) -> bool:
        """Admit at most one unit; False when nothing can be admitted now.

        Qualification work is admitted as soon as its own bound allows -- it
        takes no provider slot and no fairness turn, so it neither waits for
        provider capacity nor consumes it. Provider work is admitted only
        while a provider slot is free, through the fair transfer choice."""
        capacity = max(1, self.policy.resolution_concurrency)
        if cycle.failure is not None:
            return False
        provider_open = len(cycle.slot_bound) < capacity
        runnable = []
        for transfer in await self._resolution_population():
            found = await self._resolution_work(cycle, transfer, capacity, provider_open=provider_open)
            if found is None:
                continue
            work, qualification = found
            if qualification:
                return await self._admit_work(cycle, transfer, work, qualification=True)
            runnable.append((transfer, work))
        if not runnable:
            return False
        transfer, work = await self._fair_resolution_choice(cycle, runnable)
        return await self._admit_work(cycle, transfer, work, qualification=False)

    async def _admit_work(self, cycle: _ResolutionCycle, transfer, work, *, qualification: bool) -> bool:
        if transfer.id not in cycle.locks:
            lock = self._transfer_locks.setdefault(transfer.id, asyncio.Lock())
            if lock.locked():
                return True
            await lock.acquire()
            cycle.locks[transfer.id] = lock
        group = None
        if isinstance(work, RequestRecord):
            # The census chose the transfer; the admitted unit itself always
            # runs on the request's current durable state.
            await self._resolution_census(cycle, transfer.id)
            work = next((record for record in cycle.remaining[transfer.id] if record.id == work.id), None)
            if (work is None or not self._resolution_ready(work)
                    or (work.state not in _PROVIDER_IO_REQUEST_STATES) != qualification):
                self._release_resolution_transfer(cycle, transfer.id)
                return True
            cycle.remaining[transfer.id].remove(work)
            cycle.admitted[work.id] = None
            if not qualification:
                group = await self._cached_provider_group(cycle, work)
            unit = self._serve_resolution_request(cycle, work)
        else:
            cycle.retired.add(transfer.id)
            cycle.admitted[work.id] = None
            if work.request_id:
                # The continuation serves the challenged request itself.
                cycle.admitted[work.request_id] = None
            unit = self._serve_input_continuation(cycle, work)
        task = asyncio.create_task(unit)
        cycle.units[task] = transfer.id
        if qualification:
            cycle.qualifying.add(task)
        else:
            cycle.served[transfer.id] = max(cycle.served.values(), default=0) + 1
            cycle.slot_bound.add(task)
            if group is not None:
                cycle.provider_of[task] = group
                cycle.provider_turns[group] = max(cycle.provider_turns.values(), default=0) + 1
        task.add_done_callback(lambda done: self._resolution_unit_done(cycle, done))
        return True

    async def _serve_resolution_request(self, cycle: _ResolutionCycle, record: RequestRecord):
        """One admitted request unit: admissibility, the work, then the census
        that records it as served and discovers what it made runnable."""
        if not await self._resolution_live(record.transfer_id):
            # Paused or retired after it entered the cycle. Nothing was
            # served: the request keeps its incarnation, and the transfer is
            # out of this cycle until ``_resolution_opportunity`` names it.
            del cycle.admitted[record.id]
            cycle.retired.add(record.transfer_id)
            return None
        changed = await self._process_request(record)
        if record.state not in _PROVIDER_IO_REQUEST_STATES:
            # A qualification unit consumes its hand-off whatever it decided,
            # so its census records it as served, never as handed off again.
            cycle.carried.pop(record.id, None)
        await self._resolution_census(cycle, record.transfer_id, served=record.id)
        return changed

    async def _serve_input_continuation(self, cycle: _ResolutionCycle, challenge: InputChallenge):
        """One admitted provider- or evidence-input continuation. Whatever it
        changed -- the challenge cleared or replaced, requests created, a
        writer admitted -- the scheduler re-enters the transfer from current
        truth through its ordinary entry path: liveness, the CURRENT challenge,
        then the census. A challenge that is still current keeps blocking the
        transfer, and its identity is never continued twice in one cycle; the
        challenged request is recorded as served by it, exactly like an
        ordinary request unit."""
        if challenge.origin == InputOrigin.EVIDENCE:
            changed = await self._continue_evidence_input(challenge)
            # The answered question's continuation is the authentication
            # boundary only: the challenged request's decision is ordinary
            # work of this cycle, admitted like any other request once its
            # transfer asks nothing.
            if challenge.request_id:
                cycle.admitted.pop(challenge.request_id, None)
        else:
            # A provider question interrupted its request's resolution: the
            # answer resumes that resolution, which is this unit.
            changed = await self._continue_provider_input(challenge)
            if challenge.request_id:
                await self._resolution_census(cycle, challenge.transfer_id, served=challenge.request_id)
        self._resolution_opportunity(challenge.transfer_id)
        return changed

    @staticmethod
    def _release_resolution_transfer(cycle: _ResolutionCycle, transfer_id: int) -> None:
        """The per-transfer lock is held only while units of it are in flight."""
        if not cycle.in_flight(transfer_id) and transfer_id in cycle.locks:
            cycle.locks.pop(transfer_id).release()

    @staticmethod
    def _resolution_unit_done(cycle: _ResolutionCycle, task: asyncio.Task) -> None:
        transfer_id = cycle.units.pop(task, None)
        if transfer_id is None:
            return
        cycle.slot_bound.discard(task)
        cycle.qualifying.discard(task)
        cycle.provider_of.pop(task, None)
        TransferEngine._release_resolution_transfer(cycle, transfer_id)
        if not task.cancelled():
            if task.exception() is not None:
                cycle.failure = cycle.failure or task.exception()
            elif task.result():
                cycle.changed.add(transfer_id)
        cycle.opportunity.set()

    async def _drain_resolution_units(self, cycle: _ResolutionCycle) -> None:
        """A cycle that ends early (failure/cancellation) leaves no unit behind."""
        pending = tuple(cycle.units)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in pending:
            self._resolution_unit_done(cycle, task)
        for transfer_id in tuple(cycle.locks):
            self._release_resolution_transfer(cycle, transfer_id)

    async def _process_request(self, record: RequestRecord):
        if not self._resolution_ready(record) or not await self._resolution_live(record.transfer_id):
            return
        try:
            if record.state == "pending":
                return await self._resolve(record)
            elif record.state == "waiting":
                async with self._resolution_slot():
                    return await self._observe_resource(record)
            # Neither remaining state performs provider-resolution I/O.
            self._resolution_slot_released()
            if record.state == "materializing":
                candidates = self._carried_candidates(
                    record.id, await self.repository.resolved_candidates(record.id))
                if candidates:
                    await self._materialize(record, candidates)
                else:
                    raise TransferError(self._error(Category.RECOVERY_FAILED, Stage.RECONCILIATION, domain=Domain.RECONCILIATION))
            elif record.state == "resolving":
                armed = await self.repository.armed_resolution(record.id)
                if armed is not None and await self.repository.hold_uncertain_resolution(armed, NormalizedError(
                        Domain.RECONCILIATION, Category.RECOVERY_FAILED, Stage.RECONCILIATION,
                        integration_id=armed.provider_id, mutation=MutationOutcome.UNCERTAIN,
                        diagnostic="interrupted while the provider was asked to create the resource"), self.clock()):
                    # Interrupted inside a productive call it had armed: the
                    # provider may have created the resource, so the ordinary
                    # creation reconciliation settles it before anything else.
                    return
                error = self._error(Category.RECOVERY_FAILED, Stage.RECONCILIATION, domain=Domain.RECONCILIATION)
                await self.repository.request_failure(record.id, error, None)
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc, integration_id="", domain=Domain.INTERNAL, stage=Stage.RECONCILIATION)
            await self._request_failure(record, error)

    async def _candidate_signature(self, transfer_id: int) -> tuple:
        """The transfer's committed canonical candidate set, comparable."""
        return tuple((artifact.id, artifact.state, artifact.selected,
                      tuple(sorted(str(candidate.id) for candidate in artifact.candidates)))
                     for artifact in await self.repository.artifacts(transfer_id))

    def _candidates_committed(self, transfer_id: int) -> None:
        listener = self.candidate_publication
        if listener is not None:
            listener(transfer_id)

    def _hand_off_materialization(self, record: RequestRecord, candidates) -> bool:
        """A provider unit of the running cycle whose resolution result is
        durable (``state='materializing'``) ends there: its decision --
        evidence, equivalence, the canonical commit -- is admitted as the
        cycle's own QUALIFICATION work (``_resolution_work``), so it never
        holds the admission that provider I/O needs. The provider's in-memory
        candidates go with it (``_ResolutionCycle.carried``). Outside an
        admitted provider unit nothing is handed off: the caller decides at
        once, as before. Returns whether it was handed off."""
        cycle = self._resolution_cycle
        task = asyncio.current_task()
        if cycle is None or task not in cycle.units or task in cycle.qualifying:
            return False
        cycle.carried[record.id] = tuple(candidates)
        return True

    def _carried_candidates(self, request_id: str, durable) -> tuple:
        """The candidates a qualification unit decides: the provider's own
        in-memory answer its resolution unit handed off when it names exactly
        the durable result's candidates (so transient execution material is
        not issued a second time), else the durable result -- the restart
        path. The hand-off is consumed either way."""
        cycle = self._resolution_cycle
        carried = cycle.carried.pop(request_id, None) if cycle is not None else None
        if carried and sorted(str(item.id) for item in carried) == sorted(str(item.id) for item in durable):
            return carried
        return tuple(durable)

    def capacity_only_blocked_ids(self) -> frozenset[int]:
        """Artifact ids the REAL dispatch path most recently confirmed are
        blocked ONLY by execution capacity (Section 9). Reset every
        reconcile cycle, so this reflects at most one scheduler tick of
        staleness -- an artifact not dispatch-attempted this cycle (paused,
        an input challenge, retry not yet elapsed, or simply not yet
        reached) is correctly absent rather than optimistically carried
        forward."""
        return frozenset(self._capacity_only_blocked)

    def restart_consent_ids(self) -> frozenset[int]:
        """Transfers whose operator promotion the REAL capacity check found
        waiting only on restarts nobody confirmed (``_displace_for``) in the
        most recent pass: the operator may reaffirm their place, confirming
        the current consequence. Same staleness as ``capacity_only_blocked_ids``."""
        return frozenset(self._restart_consent)

    async def pause_restart_writers(self, transfer_ids=None) -> list[dict]:
        """The writers a DownloadPulse Pause would restart now
        (``pause_discards_progress``), of ``transfer_ids`` or of every
        transfer: read from the current writers' durable facts and their
        executors' declared capabilities, nothing else. Each writer is owned
        work, so its executor is the one its handle is bound to
        (``executor_for_handle``), whatever that integration's enabled state.
        A read; it pauses nothing."""
        wanted = None if transfer_ids is None else frozenset(int(item) for item in transfer_ids)
        writers = []
        for writer in await self.repository.queue_writers():
            executor = self.registry.executor_for_handle(writer["handle"])
            if (executor is not None and (wanted is None or int(writer["transfer_id"]) in wanted)
                    and pause_discards_progress(writer, executor)):
                writers.append(writer)
        return writers

    async def pause_restart_ids(self) -> frozenset[int]:
        """Transfers a Pause would restart now: the Downloads projection's
        ``pause_discards_progress`` (the row's Stop). Read once per page."""
        return frozenset(int(writer["transfer_id"]) for writer in await self.pause_restart_writers())

    async def resume_restart_ids(self, transfer_ids) -> frozenset[int]:
        """Paused transfers of ``transfer_ids`` whose Resume starts over: an
        unfinished artifact's last writer discarded what it had acquired
        (``resume_restarts``). The Downloads projection's ``resume_restarts``
        (the row's Restart). The attempt is owned work: its executor is the
        one its stored handle is bound to (``executor_for_handle``). Read once
        per page."""
        return frozenset(
            int(attempt["transfer_id"]) for attempt in await self.repository.paused_ended_attempts(transfer_ids)
            if resume_restarts(attempt, self.registry.executor_for_handle(attempt["handle"])))

    async def _require_pause_consent(self, transfer_ids, confirmed) -> None:
        """The in-app Pause All and bulk pause consent: refuse, changing
        nothing, while a writer of ``transfer_ids`` (``None``: every
        transfer) that the pause would restart is not among the ``confirmed``
        attempts (``RestartConfirmationRequired`` with every such writer, so
        one confirmation covers the whole current consequence). The caller
        holds the execution-admission lock and writes its pause intent in
        that same hold, so no writer starts between this answer and the
        pause."""
        writers = await self.pause_restart_writers(transfer_ids)
        if any(writer["attempt_id"] not in confirmed for writer in writers):
            names = await self.repository.display_names({writer["transfer_id"] for writer in writers})
            raise RestartConfirmationRequired(affected_transfers(writers, names), changed=bool(confirmed))

    async def fence_pause_selection(self, transfer_ids, *, confirmed: frozenset[str]) -> None:
        """The in-app bulk pause's consent and intents, in one hold of the
        execution-admission lock: refused unchanged unless every restart it
        causes is ``confirmed`` (``_require_pause_consent``); otherwise each
        existing transfer of the selection holds its pause intent before any
        admission can start a writer for it. Each is then paused as before."""
        ids = tuple(dict.fromkeys(int(item) for item in transfer_ids))
        async with self._dispatch_lock:
            await self._require_pause_consent(ids, frozenset(confirmed))
            for transfer_id in ids:
                if await self.repository.get(transfer_id) is not None:
                    await self.repository.set_pause_and_fence(transfer_id, True)

    async def reconcile_executions(self):
        """Reconcile cleanup obligations, then active execution attempts."""
        async with self._execution_cycle_lock:
            self._capacity_only_blocked = set()
            self._waiting_rank = None
            self._yielding = {}
            self._restart_consent = {}
            started = time.monotonic()
            counts = self._pass_counts = collections.Counter()
            await self._cleanup_executions_pending()
            await self._delete_payload_pending()
            transfers = await self.repository.active()
            artifacts_by_transfer = {transfer.id: await self.repository.artifacts(transfer.id) for transfer in transfers}
            challenges = {transfer.id: await self.challenges.current(transfer.id) for transfer in transfers}
            grouped = {}
            for transfer in transfers:
                for artifact in artifacts_by_transfer[transfer.id]:
                    if artifact.execution and artifact.state in OBSERVED_EXECUTION_STATES:
                        grouped.setdefault(artifact.execution.executor_id, []).append(artifact.execution)
            observations = ObservationBatch()
            reservation_facts = {}
            throughput_samples = {}
            for executor_id, handles in grouped.items():
                # Batched observation of work that already exists: resolved
                # through the bound-execution seam, never the claim router.
                executor = self.registry.executor_for_handle(handles[0])
                if executor is None:
                    continue
                observations.writes.update((handle.attempt_id, self.repository.execution_writes(handle.attempt_id))
                                           for handle in handles)
                snapshot = await self._observe_batch(executor, tuple(handles))
                # The counters are as of the executor's answer, not the request.
                observed_at = self.throughput.clock()
                certain = snapshot.error is None
                for handle, observation in zip(handles, snapshot.observations):
                    try:
                        observation = await self._accept_observation(handle, observation)
                    except TransferError as exc:
                        observation = ExecutionObservation(handle, ExecutionState.UNKNOWN, error=exc.error)
                    observations[handle.attempt_id] = observation
                    throughput_samples[handle.attempt_id] = (observed_at, self._acquired_bytes(observation))
                    certain = certain and observation.error is None and observation.state != ExecutionState.UNKNOWN
                observed = [observations[handle.attempt_id] for handle in handles]
                reservation_facts[executor_id] = (certain, any(
                    item.resumable and item.activity.bandwidth_reservation_required
                    for item in observed), any(
                    item.state == ExecutionState.RUNNING and item.error is None and item.activity.network_active
                    for item in observed), handles)
            # A complete pass over the executions that actually hold live
            # handles: one that is gone, paused or finished leaves no rate.
            self.throughput.record(throughput_samples)
            # The bandwidth owner's demand facts read the rates this pass just
            # recorded; it mutates ceilings only under the admission lock.
            async with self._dispatch_lock:
                await self.runtime.observe({
                    executor_id: ExecutorDemand(certain, required, acquiring,
                                                sum(self.throughput.rate(handle.attempt_id) for handle in handles))
                    for executor_id, (certain, required, acquiring, handles) in reservation_facts.items()})
            for transfer in transfers:
                challenge = challenges[transfer.id]
                # A pre-writer question (provider or evidence origin) concerns a
                # source that has no writer: it never holds back the writers of
                # the transfer's other sources. An execution question does.
                await self._process_executions(transfer.id, artifacts_by_transfer[transfer.id], observations,
                                               dispatch_allowed=challenge is None
                                               or challenge.origin != InputOrigin.EXECUTOR)
                if challenge is None and await self.challenges.release_provider_holds(transfer.id):
                    # A resolution held unasked re-enters ordinary resolution.
                    self._resolution_opportunity(transfer.id)
                if challenge and challenge.origin == InputOrigin.EXECUTOR and await self._live(transfer.id, admission=True):
                    await self._continue_executor_input(challenge, await self.repository.artifacts(transfer.id))
            await self._release_runtime_reservations()
            self._pass_counts = None
            self._yielding = {}
            # One aggregate line per completed pass: counts and durations only.
            logger.debug(
                "Execution pass: %.3f s; transfers=%d artifacts=%d live=%d queued=%d stale=%d held=%d "
                "capacity_only=%d refreshes=%d refreshed=%d refresh_failed=%d refresh_time=%.3f s starts=%d",
                time.monotonic() - started, len(transfers), sum(len(items) for items in artifacts_by_transfer.values()),
                sum(len(handles) for handles in grouped.values()), counts["queued"], counts["stale"], counts["held"],
                len(self._capacity_only_blocked), counts["refreshes"], counts["refreshed"], counts["refresh_failed"],
                counts["refresh_time"], counts["starts"])
        # Succeeded writers wait out their stability interval here, with the
        # cycle lock released: the fast observation keeps running meanwhile.
        await self._verify_pending()

    async def sample_throughput(self, writers: tuple | None = None) -> None:
        """THE fast observation of live writers, at presentation cadence.

        The reconcile cycle walks every artifact and its pace grows with the
        size of a decomposition; a writer it starts is otherwise not seen
        again until the next cycle. This observes exactly the live writers
        (``live_execution_handles``: bounded by the execution width) through
        the one batched observation per executor and the one acceptance
        point, and from that one observation:

        * the throughput samples, by the cycle's own rule;
        * factual nonterminal activity (queued, running, paused) persisted by
          the one execution owner, guarded in its own transaction
          (``live_only``) so it never overwrites terminal or newer truth; a
          transfer whose writer's state moved is aggregated once.

        It decides nothing: no terminal handling, recovery, verification,
        candidate, provider or admission decision -- an UNKNOWN, terminal or
        erroring observation is left to the reconcile cycle. It never waits
        for the cycle.

        ``writers``: the live writers (``live_execution_handles``) when the
        caller has just read them -- the application reads them first, so
        that with none it reads nothing else and with some it reads its
        projection before this persists their progress. With none, the
        meter still records the empty sample, so the speed decays to zero."""
        statuses = {ExecutionState.RUNNING: "downloading", ExecutionState.QUEUED: "queued",
                    ExecutionState.PAUSED: "paused"}
        if writers is None:
            writers = await self.repository.live_execution_handles()
        grouped: dict[str, list] = {}
        for transfer_id, status, handle in writers:
            grouped.setdefault(handle.executor_id, []).append((transfer_id, status, handle))
        samples, moved = {}, set()
        for executor_id, live in grouped.items():
            executor = self.registry.executor_for_handle(live[0][2])
            if executor is None:
                continue
            writes = {handle.attempt_id: self.repository.execution_writes(handle.attempt_id)
                      for _transfer, _status, handle in live}
            snapshot = await self._observe_batch(executor, tuple(handle for _transfer, _status, handle in live))
            # The counters are as of the executor's answer, not the request.
            observed_at = self.throughput.clock()
            for (transfer_id, status, handle), observation in zip(live, snapshot.observations):
                try:
                    observation = await self._accept_observation(handle, observation)
                    samples[handle.attempt_id] = (observed_at, self._acquired_bytes(observation))
                    lock = self._convergence_lock(handle.attempt_id)
                    if observation.state not in statuses or observation.error is not None or lock.locked():
                        continue                           # a control owner is deciding this writer now
                    async with lock:
                        if (await self.repository.execution(observation, live_only=True,
                                                            expected_writes=writes[handle.attempt_id])
                                and status != statuses[observation.state]):
                            moved.add(transfer_id)
                except TransferError:
                    continue
        self.throughput.record(samples)
        # A higher sustained peak is recorded once it clears the last written one
        # by 2%, so a rising transfer does not write at every pass.
        peak = self.throughput.raise_sustained_peak()
        if peak and peak >= self._persisted_sustained_peak * 1.02:
            await self.repository.raise_throughput_sustained_peak(peak)
            self._persisted_sustained_peak = peak
        for transfer_id in sorted(moved):
            await self._aggregate(transfer_id)

    async def acquisition_etas(self, transfer_ids) -> dict[int, tuple]:
        """The estimates alone (``acquisition_progress``), for a surface that
        shows no rate."""
        etas, _rates = await self.acquisition_progress(transfer_ids)
        return etas

    async def acquisition_progress(self, transfer_ids) -> tuple[dict[int, tuple], dict[int, int]]:
        """THE estimated time remaining of each given transfer that has one,
        ``transfer id -> (seconds, held, estimated, indeterminate)``, as it is
        shown: its accountable remaining acquisition work
        (``TransferRepository.acquisition_work``) over the rates this engine's
        one throughput meter measures for the attempts acquiring it
        (``runtime_telemetry.acquisition_eta``), presented by this engine's one
        ``EtaPresentation``. Every surface reads it here; none estimates or
        smooths on its own.

        With it, from the same attempts, each transfer's current download
        rate, ``transfer id -> bytes/second``: those attempts' combined rate on
        the meter the global speed sums (``ExecutionThroughputMeter.combined_rate``).
        Each artifact's one current writer counts once, so a superseded
        route, another transfer's writer or a paused, finished or
        post-processing writer never adds to it. Absent where it is unknown:
        no attempt acquiring, observation not current, or no attempt's byte
        counter moved yet."""
        transfer_ids = list(transfer_ids)
        now = self.throughput.clock()                      # read before the work: never newer than it
        work = await self.repository.acquisition_work(transfer_ids)
        etas, rates = {}, {}
        for transfer_id in transfer_ids:
            remaining, attempts, estimated = work.get(transfer_id, (None, (), False))
            # What the figure is measured from: the writers and which of them
            # have a rate. A writer starting or becoming measured changes the
            # figure's basis, never a change of pace to be smoothed.
            basis = (attempts, tuple(attempt for attempt in attempts
                                     if self.throughput.acquisition_rate(attempt) is not None))
            eta = self.eta_presentation.present(
                transfer_id, basis, acquisition_eta(remaining, attempts, self.throughput, estimated=estimated), now)
            if eta is not None:
                etas[transfer_id] = eta
            rate = self.throughput.combined_rate(attempts)
            if rate is not None:
                rates[transfer_id] = rate
        self.eta_presentation.retire(now, keep=etas)
        return etas, rates

    @staticmethod
    def _acquired_bytes(observation) -> int | None:
        """An execution's cumulative acquired-byte counter while it is
        acquiring, else ``None``: a paused, post-processing, terminal, unknown
        or erroring execution has no rate, whatever it last reported."""
        if (observation.state == ExecutionState.RUNNING and observation.error is None
                and observation.activity.network_active):
            return max(0, int(observation.progress.completed_bytes or 0))
        return None

    async def _release_runtime_reservations(self):
        """Positive durable truth that an executor holds no live native work
        releases its bandwidth reservation; remaining shares may then rise."""
        async with self._dispatch_lock:
            await self.runtime.release_absent(await self.repository.executors_with_live_work())

    async def _observe_batch(self, executor, handles: tuple[ExecutionHandle, ...]) -> ExecutionSnapshot:
        """The one executor observation call: one neutral batch per executor.

        Returns exactly one observation per requested handle, in order. A
        native/batch failure never becomes an empty or absent snapshot: every
        affected handle is UNKNOWN with the snapshot's error."""
        try:
            snapshot = await executor.observe_many(tuple(handles))
            if not isinstance(snapshot, ExecutionSnapshot):
                raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
            if snapshot.error:
                return ExecutionSnapshot(tuple(ExecutionObservation(handle, ExecutionState.UNKNOWN, error=snapshot.error)
                                               for handle in handles), snapshot.error)
            by_attempt = {}
            for observation in snapshot.observations:
                if not isinstance(observation, ExecutionObservation) or observation.handle.attempt_id in by_attempt:
                    raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
                by_attempt[observation.handle.attempt_id] = observation
            if set(by_attempt) != {handle.attempt_id for handle in handles}:
                raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
            return ExecutionSnapshot(tuple(by_attempt[handle.attempt_id] for handle in handles))
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=executor.descriptor.id, domain=Domain.EXECUTOR, stage=Stage.RECONCILIATION)
            return ExecutionSnapshot(tuple(ExecutionObservation(handle, ExecutionState.UNKNOWN, error=error)
                                           for handle in handles), error)

    async def observe_existing(self, executor, handles: tuple[ExecutionHandle, ...]) -> ExecutionSnapshot:
        """Batched READ of work this application already owns.

        The same one observation call every reconcile cycle makes -- same batch
        contract, same one-observation-per-handle guarantee, same
        never-fabricate-absence rule on failure -- with no acceptance step.
        A read must not move canonical state, so ``_accept_observation``
        remains the single acceptance point and stays on the reconcile cadence
        where it belongs. Nothing here is a second observation path: it is the
        existing one, without the write.
        """
        return await self._observe_batch(executor, tuple(handles))

    async def _observe_execution(self, executor, handle: ExecutionHandle) -> ExecutionObservation:
        """Observe one execution through the batch contract and accept it."""
        observed = (await self._observe_batch(executor, (handle,))).observations[0]
        return await self._accept_observation(handle, observed)

    async def _accept_observation(self, handle: ExecutionHandle, observed) -> ExecutionObservation:
        """THE acceptance of every executor observation for ``handle``.

        The observation must name the same executor and DP attempt. Its
        handle is either the persisted one, or that handle's one legal native
        binding (``None`` -> value), which is durably bound here BEFORE the
        observation can be persisted. Every other handle mutation is refused."""
        if not isinstance(observed, ExecutionObservation) or not isinstance(observed.handle, ExecutionHandle):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
        if not isinstance(observed.state, ExecutionState) or not isinstance(observed.activity, ExecutionActivity) \
                or not isinstance(observed.controls, frozenset) \
                or any(not isinstance(item, ExecutionControl) for item in observed.controls):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
        if observed.handle == handle:
            return observed
        if handle.binds(observed.handle) and await self.repository.bind_execution_handle(handle, observed.handle):
            return observed
        raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))

    @staticmethod
    def _controls(executor, observed: ExecutionObservation) -> frozenset:
        """Controls usable now: advertised by the current observation AND
        backed by the executor's static per-execution control capability."""
        return observed.controls if executor.capabilities.per_execution_pause else frozenset()

    async def _cancel_execution(self, executor, handle: ExecutionHandle) -> ExecutionObservation:
        """Ask the executor to stop native work and accept the observed truth.

        The result proves a stop only when it is ``stopped``; an unconfirmed
        or lost acknowledgement stays uncertain (UNKNOWN) and keeps its
        reservation, cleanup authority and material ownership."""
        try:
            observed = await executor.cancel(handle)
        except Exception as exc:
            observed = ExecutionObservation(handle, ExecutionState.UNKNOWN,
                                            error=self._executor_cleanup_exception(executor.descriptor.id, exc))
        return await self._accept_observation(handle, observed)

    @staticmethod
    def _cancellation_outcome(observed: ExecutionObservation, initiator=CancellationInitiator.USER) -> TransferOutcome:
        if observed.stopped:
            return TransferOutcome(OutcomeKind.CANCELLED, cancellation_initiator=initiator)
        return TransferOutcome(OutcomeKind.FAILURE, observed.error or NormalizedError(
            Domain.RECONCILIATION, Category.RECONCILIATION_FAILED, Stage.CLEANUP, retryability=Retryability.BACKOFF))

    def _work(self, artifact: Artifact, candidate: TransferCandidate,
              attempt_id: str | None = None) -> ExecutionWork:
        """Core output policy for one artifact's selected subject.

        The artifact's durable attempt is carried when it has one, so an
        executor can name attempt-scoped native transient material.
        """
        if attempt_id is None and artifact.execution is not None:
            attempt_id = artifact.execution.attempt_id
        return ExecutionWork(ExecutionSubject.of(candidate),
                             materialization_plan(self.root, artifact.target, candidate.materialization),
                             attempt_id)

    def _footprint(self, executor, work: ExecutionWork) -> ExecutionFootprint:
        footprint = executor.footprint(work)
        if not isinstance(footprint, ExecutionFootprint):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.QUEUE))
        validate_plan(self.root, work.materialization, footprint)
        return footprint

    def _artifact_work(self, artifact: Artifact, executor=None):
        """(executor, work, footprint) for an artifact's current selection; the
        executor is the attempt's own when one exists, else the core-selected
        claimant."""
        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
        if candidate is None:
            return executor, None, None
        if executor is None:
            executor = (self.registry.executor_for_handle(artifact.execution) if artifact.execution
                        else self.registry.executor_for_subject(ExecutionSubject.of(candidate)))
        if executor is None:
            return None, None, None
        work = self._work(artifact, candidate)
        return executor, work, self._footprint(executor, work)

    async def _current_artifact(self, transfer_id: int, artifact_id: int):
        return next(iter(await self.repository.artifacts(transfer_id, artifact_id=artifact_id)), None)

    def _convergence_lock(self, attempt_id: str):
        return self._execution_convergence_locks.setdefault(attempt_id, asyncio.Lock())


    @staticmethod
    def _control_error(exc, executor_id: str):
        if isinstance(exc, TransferError):
            error = exc.error
            if error.category != Category.UNMAPPED_EXECUTOR_ERROR:
                return error
            diagnostic = error.diagnostic
        else:
            native = unknown_failure(exc, integration_id=executor_id, domain=Domain.EXECUTOR, stage=Stage.RECONCILIATION)
            if native.category != Category.UNMAPPED_EXECUTOR_ERROR:
                return native
            diagnostic = native.diagnostic
        return NormalizedError(
            Domain.RECONCILIATION, Category.RECONCILIATION_FAILED, Stage.RECONCILIATION,
            retryability=Retryability.BACKOFF,
            operator_action_required=False, integration_id=executor_id, diagnostic=diagnostic,
        )

    async def _converge_execution(self, artifact: Artifact, executor, observed: ExecutionObservation | None = None,
                                  *, persist_passive=True):
        """Single native control owner for one durable execution attempt.

        Callers may arrive with stale observations. Any observation that would
        trigger a native mutation is revalidated while holding the per-execution
        lock, so explicit controls and scheduler reconciliation cannot both emit
        the same pause/unpause. A control is invoked only while the CURRENT
        observation advertises it (and the executor statically supports
        per-execution control); an unavailable control is never guessed at --
        the execution stays observed and owned until a later observation offers
        it. Durable pause intent is reread after every native action, allowing a
        newer opposite intent to win before ownership is released. Scheduler
        callers can leave passive observation persistence to activity accounting
        so byte progress is measured before it is stored.
        """
        if artifact.execution is None:
            return observed
        handle = artifact.execution
        controllable = executor.capabilities.per_execution_pause
        pause_writer = stale_writer = source_transition = unresolved_transition = yield_writer = False
        async with self._convergence_lock(handle.attempt_id):
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if current is None or current.execution is None or current.execution.attempt_id != handle.attempt_id:
                return observed or ExecutionObservation(handle, ExecutionState.UNKNOWN, error=self._error(
                    Category.OWNERSHIP_CONFLICT, Stage.RECONCILIATION, domain=Domain.LIFECYCLE,
                    retryability=Retryability.NEVER,
                ))
            handle = current.execution
            try:
                transfer = await self.repository.get(artifact.transfer_id)
                desired_paused = bool(transfer and transfer.paused) or await self.repository.globally_paused()
                mutation_implied = observed is None or (controllable and (
                    (desired_paused and observed.state in {ExecutionState.QUEUED, ExecutionState.RUNNING})
                    or (not desired_paused and observed.state == ExecutionState.PAUSED)))
                if mutation_implied:
                    observed = await self._observe_execution(executor, handle)
                else:
                    observed = await self._accept_observation(handle, observed)
                handle = observed.handle

                for _ in range(4):
                    current = await self._current_artifact(artifact.transfer_id, artifact.id)
                    if current is None or current.execution is None or current.execution.attempt_id != handle.attempt_id:
                        return observed
                    transfer = await self.repository.get(artifact.transfer_id)
                    if transfer is None or transfer.state in {TransferState.DELETED, TransferState.COMPLETED, TransferState.CONSOLIDATED, TransferState.CANCELLED}:
                        return observed
                    desired_paused = transfer.paused or await self.repository.globally_paused()
                    controls = self._controls(executor, observed)

                    if observed.state in {ExecutionState.UNKNOWN, ExecutionState.FAILED, ExecutionState.ABSENT,
                                          ExecutionState.CANCELLED, ExecutionState.SUCCEEDED}:
                        if desired_paused and await self._retire_lost_writer(
                                current, observed, prior_states=frozenset({ExecutionState.PAUSED})):
                            return observed
                        if persist_passive:
                            await self.repository.execution(observed)
                        return observed

                    # An inherited native object whose source replacement is
                    # unproven is never paused-then-resumed or left acquiring
                    # here: only the one native-transition reconciliation acts.
                    if await self.repository.native_transition_from(handle.attempt_id):
                        unresolved_transition = True
                        break

                    if desired_paused:
                        # DownloadPulse owns pause: a writer still able to make
                        # progress is retired through the one writer
                        # retirement below, never merely paused natively --
                        # including a parked job observed acquiring again. Only
                        # a job of an executor that resumes its own quiesced
                        # job (``parks_on_pause``) stays paused natively.
                        parkable = parks_on_pause(executor.capabilities)
                        if observed.state in {ExecutionState.QUEUED, ExecutionState.RUNNING} or (
                                observed.state == ExecutionState.PAUSED and not parkable):
                            pause_writer = True
                            break
                        if persist_passive:
                            await self.repository.execution(observed)
                        return observed

                    # Selected this pass to yield its slot to an operator-
                    # promoted transfer: through the one writer retirement
                    # below, never a pause intent, and only if the promoted
                    # transfer is still eligible now.
                    owed = self._yielding.pop(handle.attempt_id, None)
                    if (owed is not None and observed.state in {ExecutionState.QUEUED, ExecutionState.RUNNING}
                            and await self._yield_due(current, observed, owed)):
                        yield_writer = True
                        break

                    if observed.state == ExecutionState.PAUSED and ExecutionControl.RESUME in controls:
                        async with self._dispatch_lock:
                            current = await self._current_artifact(artifact.transfer_id, artifact.id)
                            transfer = await self.repository.get(artifact.transfer_id)
                            if (current is None or current.execution is None
                                    or current.execution.attempt_id != handle.attempt_id
                                    or transfer is None or transfer.paused or await self.repository.globally_paused()
                                    or not self.dispatch_permitted):
                                continue
                            # Universal execution-admission invariant
                            # (Workstream A, specification section 7.5): an
                            # existing PAUSED execution handle is not proof of
                            # authorization. Resuming it is a native side
                            # effect; it must stop for the same HOLD/STALE
                            # authority a fresh dispatch would. HOLD is
                            # ordinary waiting state -- stay paused, no
                            # mutation, no error, no retry consumption.
                            admission = await self.repository.materialization_authorization(current)
                            if admission.kind != MaterializationAdmissionKind.PROCEED:
                                if persist_passive:
                                    await self.repository.execution(observed)
                                return observed
                            # A parked job's private state never survives an
                            # incompatible material generation: such a writer is
                            # retired, and the planner continues portably.
                            if await self.repository.material_writer_stale(handle):
                                stale_writer = True
                                break
                            # A paused source switch completes only here, at
                            # Resume: never a plain resume on the old source.
                            if await self.pending_source(current) is not None:
                                source_transition = True
                                break
                            occupied = await self.repository.occupied_execution_slots(
                                self.clock(), exclude_artifact_id=artifact.id,
                            )
                            if (occupied >= max(1, self.policy.max_active_executions)
                                    or self._outranked(transfer) or not await self.runtime.admit(executor)):
                                if persist_passive:
                                    await self.repository.execution(observed)
                                return observed
                            # Decided again at the native boundary itself: a
                            # rebind committed while this pass was deciding
                            # leaves the parked job parked.
                            if (await self.repository.materialization_authorization(current)).kind != \
                                    MaterializationAdmissionKind.PROCEED:
                                if persist_passive:
                                    await self.repository.execution(observed)
                                return observed
                            await self.repository.execution(ExecutionObservation(
                                handle, ExecutionState.QUEUED, observed.progress, activity=observed.activity,
                            ))
                        observed = await self._accept_observation(handle, await executor.resume(handle))
                        await self.repository.execution(observed)
                        continue

                    if persist_passive:
                        await self.repository.execution(observed)
                    return observed

                if not (pause_writer or stale_writer or source_transition or unresolved_transition or yield_writer):
                    return ExecutionObservation(handle, ExecutionState.UNKNOWN, observed.progress, NormalizedError(
                        Domain.RECONCILIATION, Category.RECONCILIATION_FAILED, Stage.RECONCILIATION,
                        retryability=Retryability.BACKOFF,
                        operator_action_required=False, integration_id=executor.descriptor.id,
                    ))
            except Exception as exc:
                return ExecutionObservation(handle, ExecutionState.UNKNOWN,
                    error=self._control_error(exc, executor.descriptor.id))
        # Outside the per-execution lock: the one writer retirement takes it.
        if yield_writer:
            return await self._yield_writer(replace(artifact, execution=handle), executor, observed)
        if stale_writer:
            return await self._retire_stale_writer(replace(artifact, execution=handle), executor, observed)
        if source_transition:
            return await self._complete_source_transition(replace(artifact, execution=handle), observed)
        if unresolved_transition:
            await reconcile_native_transition(self, artifact.transfer_id, artifact.id)
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if current is not None and current.execution is not None and current.execution.attempt_id == handle.attempt_id:
                return await self._observe_execution(executor, handle)
            return ExecutionObservation(handle, ExecutionState.CANCELLED)
        error = await self._pause_writer(replace(artifact, execution=handle))
        if error is not None:
            return ExecutionObservation(handle, ExecutionState.UNKNOWN, observed.progress, error)
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is not None and current.execution is not None and current.execution.attempt_id == handle.attempt_id:
            # Parked (native private resume): observe what is really there now.
            return await self._observe_execution(executor, handle)
        return ExecutionObservation(handle, ExecutionState.CANCELLED)

    async def _process_executions(self, transfer_id, artifacts, observations, *, dispatch_allowed=True):
        for artifact in artifacts:
            if not await self._live(transfer_id):
                break
            try:
                if artifact.execution and artifact.state in OBSERVED_EXECUTION_STATES:
                    executor = self.registry.executor_for_handle(artifact.execution)
                    if executor is None:
                        error = self._error(Category.UNSUPPORTED_CAPABILITY, Stage.RECONCILIATION, domain=Domain.REQUEST, retryability=Retryability.NEVER)
                        await self.repository.artifact_state(artifact.id, "error", error=error)
                        continue
                    observed = observations.get(artifact.execution.attempt_id)
                    expected = getattr(observations, "writes", {}).get(artifact.execution.attempt_id)
                    if observed is None:
                        expected = self.repository.execution_writes(artifact.execution.attempt_id)
                        observed = await self._observe_execution(executor, artifact.execution)
                    else:
                        observed = await self._accept_observation(artifact.execution, observed)
                    artifact = replace(artifact, execution=observed.handle)
                    observed = await self._converge_execution(artifact, executor, observed, persist_passive=False)
                    current = await self._current_artifact(transfer_id, artifact.id)
                    if current is None or current.execution is None \
                            or current.execution.attempt_id != observed.handle.attempt_id:
                        # Retired meanwhile (DownloadPulse Pause): no writer left.
                        continue
                    await self._execution_result(artifact, executor, observed, defer_verification=True,
                                                 expected_writes=expected)
                elif dispatch_allowed and await self._live(transfer_id, admission=True) and artifact.state == "queued" and artifact.retry_at <= self.clock():
                    # The pass read its artifacts before whatever committed since
                    # (a route replacement's fan-out, a new resolution): what is
                    # dispatched is the artifact as it stands now, or nothing.
                    current = await self._current_artifact(transfer_id, artifact.id)
                    if (current is not None and current.state == "queued" and current.execution is None
                            and current.retry_at <= self.clock()):
                        self._count("queued")
                        await self._dispatch(current)
                    else:
                        self._count("stale")
                elif dispatch_allowed and await self._live(transfer_id, admission=True) and artifact.state == "refresh_pending" and artifact.retry_at <= self.clock():
                    await self._refresh(artifact)
                elif (dispatch_allowed and artifact.state == "input_required"
                      and await self.challenges.current(transfer_id) is None
                      and await self._live(transfer_id, admission=True)):
                    # A sibling held for a question no longer outstanding asks
                    # (or matches) for itself again.
                    await self.repository.artifact_state(artifact.id, "queued", release=True)
            except Exception as exc:
                error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc,
                    integration_id=artifact.execution.executor_id if artifact.execution else "",
                    domain=Domain.RECONCILIATION, stage=Stage.RECONCILIATION)
                await self.repository.artifact_state(artifact.id, "error", error=error)
                await self.repository.outcome(transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
        await self._aggregate(transfer_id)

    async def _request_failure(self, record: RequestRecord, error: NormalizedError, *, attempts=None, waiting=False,
                               routed=True):
        count = record.attempts + int(waiting) if attempts is None else attempts
        consume = waiting
        # A provider's failure belongs to the provider, never to the logical
        # root: a provider-attributable failure of a root's route ends that
        # provider's route whatever stage the route had reached and however it
        # was chosen (automatically, by promotion or by the operator). One the
        # resolution policy would retry (counted against that provider's own
        # failures of this root) ends it only until the provider may re-enter
        # automatic competition: after the ordinary retry interval
        # (``retry_delay``), never before a wait the provider itself asked
        # for. That is not a same-route resolution retry, so the resolution
        # retry delay does not govern it. Another legitimate provider proceeds
        # now and the root waits only when nothing else can run. A failure
        # while observing a resource the provider already holds
        # (``waiting``) keeps retrying that resource under its budget and
        # the Stalled Timeout, and a refusal before any route attempt ran
        # (``routed`` false: DownloadPulse's own health gate on the bound route)
        # is no failure of the provider's route -- health drift alone never
        # re-decides a bound route.
        provider_local = record.parent_id is None and not waiting and routed and provider_attributable(error)
        if provider_local:
            provider_id = await self.repository.bound_route_provider(record.id)
            count = (await self.repository.provider_reentries(record.id)).get(provider_id, (0, 0.0))[0] + 1
        decision = self.policy.retry_resolution(error, count, self.clock())
        transient = (provider_local and decision.action != Recovery.TRY_ALTERNATE_PROVIDER
                     and decision.retry_at is not None)
        if decision.action == Recovery.TRY_ALTERNATE_PROVIDER or transient:
            # The bound provider had its whole route and is exhausted -- whether
            # or not any other provider remains. Its route ends and its owned
            # resource is cleaned up by the one cleanup cadence. When another
            # provider of the one canonical competition remains, the same
            # logical request continues through it, the exhausted provider
            # excluded for this routing campaign (a transiently failed one
            # until its re-entry); otherwise the request fails here,
            # truthfully, with every provider tried exhausted. Each provider's
            # transient failures spend its own retry budget, so routing can
            # never alternate between failing providers forever. No provider
            # chooses its successor.
            reentry_at = (self.clock() + max(float(self.policy.retry_delay), float(error.retry_after_seconds or 0))
                          if transient else None)
            route = await self._exhaustible_route(record, reentry_at=reentry_at)
            if route is not None and await self.repository.exhaust_route(
                    record.id, route[0], error, continues=route[1], reentry_at=reentry_at, wake_at=route[2]):
                await self.repository.outcome(record.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
                await self._cleanup_pending()
                if route[1]:
                    self._resolution_opportunity(record.transfer_id)
                else:
                    await self.canonical.settle(record.transfer_id)
                return
            if provider_local:
                # The repository refused to end this route (it already produced
                # executable work, or routing may not end it): no re-entry was
                # recorded, so the provider's count is no budget for this
                # failure. It is one of the request's own attempts -- counted
                # now unless the caller already counted it -- decided by the
                # ordinary request policy, bounded, and never handed off again.
                count = record.attempts + 1 if attempts is None else attempts
                consume = attempts is None
                decision = self.policy.retry_resolution(error, count, self.clock())
        retry_state = "waiting" if waiting and decision.action != Recovery.RERESOLVE else "pending"
        # A root's terminal failure under this policy is its own: in an
        # explicit alternative-source group it hands the group to the next
        # alternative (``request_failure``), whose routes and budget are its
        # own -- nothing about this root exhausts it.
        await self.repository.request_failure(record.id, error, decision.retry_at, retry_state=retry_state,
                                              consume_attempt=consume, advance_alternative=True)
        await self.repository.outcome(record.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
        if decision.retry_at is None:
            # A source that failed for good: the canonical owner decides
            # whether its submission cohort already proved which artifact it
            # is (a failed contribution) and whether the transfer is settled.
            await self.canonical.settle(record.transfer_id)

    async def _exhaustible_route(self, record: RequestRecord, *,
                                 reentry_at: float | None = None) -> tuple[str, bool, float] | None:
        """The provider whose route of this root request an exhaustion ends,
        whether the SAME request continues under the canonical competition,
        and from when -- routing facts only; whether the provider is
        exhausted is the policy's decision alone.

        It continues at once (``0.0``) when another provider is eligible now;
        otherwise, when a provider whose route ended on a transient failure
        (this one, with ``reentry_at``, included) will re-enter, at the
        earliest such re-entry; otherwise it does not continue.

        ``None`` when nothing can be exhausted: a member request's route
        belongs to the route that decomposed it, and administrative
        disablement of the bound provider is an explicit hard stop for
        admitted work, never exhaustion."""
        if record.parent_id is not None:
            return None
        provider_id = await self.repository.bound_route_provider(record.id)
        provider = self.registry.providers.get(provider_id) if provider_id else None
        if provider is None or not provider.descriptor.enabled:
            return None
        now = self.clock()
        declined = await self.repository.declined_route_providers(record.id)
        generic_closed = await self.repository.collection_route_authority(record.transfer_id)

        def claimants(exhausted):
            # A specialized claimant only health keeps out still remains under
            # collection route authority: the request continues and waits for
            # it, exactly as its route selection holds for it.
            return self.registry.eligible_providers(
                record.resolvable, declined=declined, exhausted=exhausted, generic_closed=generic_closed,
            ) or self.registry.unhealthy_claimants(
                record.resolvable, declined=declined, exhausted=exhausted, generic_closed=generic_closed)

        if claimants(await self.repository.exhausted_route_providers(record.id, now) | {provider_id}):
            return provider_id, True, 0.0
        permanent = await self.repository.exhausted_route_providers(record.id, math.inf)
        reentries = {other: at for other, (_failures, at) in (await self.repository.provider_reentries(
            record.id)).items() if at > now and other not in permanent and other != provider_id}
        if reentry_at is not None:
            reentries[provider_id] = reentry_at
        else:
            permanent |= {provider_id}
        later = [reentries[item.descriptor.id] for item in claimants(permanent)
                 if item.descriptor.id in reentries]
        return (provider_id, True, min(later)) if later else (provider_id, False, 0.0)

    async def _resolve(self, record: RequestRecord):
        raise NotImplementedError("_resolve is implemented by transfers.engine.TransferEngine")

    async def _apply_resolution(self, record: RequestRecord, attempt: ResolutionAttempt, provider, result: ResolutionResult,
                                *, challenge: InputChallenge | None = None, submitted=None,
                                identification: bool = False):
        lan_host = await self._consented_lan_host(record)
        result = self._authoritative_provider_result(provider.descriptor.id, result,
                                                     request_kind=record.resolvable.kind, lan_host=lan_host,
                                                     identification=identification)
        if result.declined:
            # A decline is only ever the answer to a core-run probe.
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
        if result.discovery is not None:
            if result.error or result.candidates or result.observation or result.input_required:
                raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
            record, discovered = await self._interpreted_discovery(record, provider, result, submitted,
                                                                   challenge=challenge)
            if isinstance(discovered, InputRequirement):
                await self._provider_input_required(record, attempt, provider, discovered, challenge)
                return
            result = self._authoritative_provider_result(provider.descriptor.id, discovered,
                                                         request_kind=record.resolvable.kind, lan_host=lan_host)
            if result.declined:
                return await self._provider_declined(record, attempt, provider, result, challenge)
        if result.input_required:
            if result.error or result.candidates or result.observation or not isinstance(result.input_required, InputRequirement):
                raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
            if not isinstance(provider, ProviderInputContinuation):
                raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.RESOLUTION, domain=Domain.REQUEST,
                                                retryability=Retryability.NEVER))
            resolution = await self._match_input(record.transfer_id, record.id, auth_scope(record.resolvable.payload),
                                                 result.input_required)
            if resolution.outcome == AuthOutcome.SATISFIED:
                matched = resolution.submitted
                try:
                    result = self._authoritative_provider_result(
                        provider.descriptor.id,
                        await provider.resolve_with_input(await self._with_context(record.transfer_id, record.resolvable,
                                                                                    provider, record=record),
                                                          matched),
                        request_kind=record.resolvable.kind, lan_host=lan_host)
                finally:
                    matched.discard()
                await self._settle_input(record.transfer_id, matched.token, accepted=not result.input_required)
            if result.input_required:
                await self._provider_input_required(record, attempt, provider, result.input_required, challenge)
                return
        if self._refresh_preparing_answer(provider, result) and await self._hold_root_preparation(
                record, attempt, provider, result):
            return
        if not (result.error or result.candidates or result.observation):
            # An answer naming no candidate, no resource and no failure is
            # this attempt's own FAILED outcome. It is accepted as one, so the
            # request carries it below -- never raised after the attempt was
            # already accepted as succeeded, where the failure path's
            # open-attempt write would read the closed attempt as a route an
            # operator switch released and drop the failure.
            result = replace(result, error=self._error(Category.NO_TRANSFER_CANDIDATE, Stage.RESOLUTION,
                                                       domain=Domain.RESOLUTION))
        live = await self.repository.resolution(attempt, result)
        if challenge:
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
        if not live:
            # A creation that answered after its transfer stopped being live
            # is owed what that transfer's end authorizes.
            authority = await self.repository.retired_cleanup_authority(record.transfer_id)
            if authority is not None:
                await self._cleanup_resources(record.transfer_id,
                                              explicit=authority == CleanupAuthority.USER_REQUEST)
            return
        await self._secure_root_selection(record, provider, result.observation)
        if result.error:
            await self._request_failure(record, result.error, attempts=record.attempts + 1)
        elif result.candidates:
            if not self._hand_off_materialization(record, result.candidates):
                await self._materialize(record, result.candidates)
        elif result.observation:
            await self._converge_root_observation_name(record, result.observation)
            # An executable resource -- or one whose provider executes only what
            # is selected on it and waits for that selection -- is observed in
            # this same unit by the one observation owner, never a poll later.
            if result.observation.state == ResourceState.AVAILABLE or (
                    result.observation.state == ResourceState.PREPARING and isinstance(provider, UpstreamSelection)):
                return await self._observe_resource(replace(record, resource=result.observation.resource, state="waiting", attempts=record.attempts + 1))

    async def _provider_declined(self, record: RequestRecord, attempt: ResolutionAttempt, provider,
                                 result: ResolutionResult, challenge: InputChallenge | None) -> None:
        """THE post-probe provider fallthrough: the provider's probe positively
        proved the resource is not its interpretation.

        Legal only for a conditional claim (``ProviderApplicability.conditional``)
        and only before the provider resolved the request
        (``TransferRepository.decline_route``); a bound route is never
        reopened -- a later decline of it is an ordinary failure of that
        route. Core, never the provider, then continues the SAME established
        competition without it: the next provider is whatever
        ``IntegrationRegistry.provider_for`` selects once the declined one is
        excluded. Material the operator already answered stays with the
        authentication-input owner for its lineage and scope, exactly as for
        any other consumer; a decline is not a failure and spends no attempt."""
        if (result.candidates or result.observation or result.error or result.input_required
                or result.discovery is not None or not self.registry.conditional_claim(provider, record.resolvable)):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
        outcome = await self.repository.decline_route(attempt)
        if challenge:
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
        if outcome == "bound":
            raise TransferError(self._error(Category.RESOURCE_STATE_CONFLICT, Stage.RESOLUTION,
                                            domain=Domain.RESOLUTION, retryability=Retryability.NEVER))
        if outcome != "declined":
            return
        current = next((item for item in await self.repository.requests(record.transfer_id)
                        if item.id == record.id), None)
        if current is not None:
            await self._resolve(current)

    async def _provider_input_required(self, record: RequestRecord, attempt: ResolutionAttempt, provider,
                                       requirement: InputRequirement, challenge: InputChallenge | None) -> None:
        """Ask once, through the one lifecycle, for input resolution needs --
        after the authentication-input owner had its chance to answer."""
        resolution = await self._match_input(record.transfer_id, record.id, auth_scope(record.resolvable.payload),
                                             requirement)
        requirement = resolution.requirement or requirement
        if challenge:
            try:
                await self.challenges.replace(challenge, requirement)
                return
            except InputSubmissionRejected:
                pass  # its question already retired at the transport's acceptance: ask afresh
        current = await self.challenges.current(record.transfer_id)
        # One question at a time: held unasked, released when it settles --
        # also when another request's question landed first meanwhile.
        if ((current is not None and current.request_id != record.id)
                or await self.challenges.wait_provider(attempt, requirement, provider.descriptor.id) is None):
            await self.challenges.hold_provider(attempt, provider.descriptor.id)

    async def _interpreted_discovery(self, record: RequestRecord, provider, requested: ResolutionResult,
                                     submitted=None, *, challenge: InputChallenge | None = None
                                     ) -> tuple[RequestRecord, object]:
        """THE one owner of a provider's alternate interpretation of a request.

        The request as the provider reads it is discovered first. Only when
        that reading did not reach the resource -- the server positively
        established it is not provided, or the endpoint never answered within
        its bounded Connection Timeout (``policy.alternate_interpretation_progresses``)
        -- AND the provider named an alternate reading of the same request is
        that alternate discovered -- without input: an answer only ever
        reaches the interpretation that asked for it. Once the alternate is
        reached (it answers with anything but its own absence, or its own
        silence when the first reading was silent too) it durably becomes the
        request's interpretation, so every later resolution, input scope and
        retry uses it directly and the first reading is never probed again.
        When neither is reached, a server that answered outranks a port that
        refused or stayed silent, and otherwise the operator's own reading's
        failure is the one reported."""
        try:
            return record, await self._discovered(record, provider, await self._discover(
                record, provider, requested, submitted, challenge=challenge))
        except _ServerAnswer as exc:
            primary = exc.failure
        alternate = requested.discovery.alternate
        if (alternate is None or record.interpretation is not None
                or not alternate_interpretation_progresses(primary.error)):
            raise primary
        if not isinstance(alternate, TransferRequest) or alternate.kind not in provider.descriptor.request_types:
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
        interpreted = replace(record, interpretation=alternate)
        result = self._authoritative_provider_result(
            provider.descriptor.id, await provider.resolve(await self._with_context(record.transfer_id, alternate, provider, record=record)),
            request_kind=alternate.kind,
            lan_host=await self._consented_lan_host(record))
        if (result.discovery is None or result.discovery.alternate is not None or result.error or result.candidates
                or result.observation or result.input_required):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RESOLUTION))
        try:
            outcome = await self._discover(interpreted, provider, result)
        except _ServerAnswer as exc:
            silent = not interpretation_absent(primary.error)
            unreached = alternate_interpretation_progresses(exc.failure.error)
            if not (interpretation_absent(exc.failure.error) or (silent and unreached)):
                await self.repository.record_interpretation(record.id, alternate)
                raise exc.failure from None
            answered = ((silent or primary.error.category == Category.CONNECTION_REFUSED)
                        and exc.failure.error.category == Category.SOURCE_NOT_FOUND)
            raise (exc.failure if answered else primary) from None
        await self.repository.record_interpretation(record.id, alternate)
        return interpreted, await self._discovered(interpreted, provider, outcome)

    async def _discovered(self, record: RequestRecord, provider, outcome):
        """The provider's reading of the server's answer (a requirement passes through)."""
        if isinstance(outcome, InputRequirement):
            return outcome
        return await provider.resolve_discovered(
            await self._with_context(record.transfer_id, record.resolvable, provider, record=record), outcome)

    async def _discover(self, record: RequestRecord, provider, requested: ResolutionResult, submitted=None, *,
                        challenge: InputChallenge | None = None):
        """THE core-run authenticated remote discovery a provider asked for.

        One read-only listing of one directory, before any candidate exists,
        through the executor the claim router selects for that subject -- so
        the server identity it trusts and the credential it offers are decided
        exactly as for execution. The authentication-input owner answers any
        requirement it can (its material is settled by the listing's outcome);
        otherwise the requirement is returned for the one INPUT_REQUIRED
        lifecycle. Returns the server's neutral answer (or that requirement);
        ``_interpreted_discovery`` hands an answer to the provider.

        The material is settled at the transport's acceptance, not at the end
        of the listing, and the operator's answered question (``challenge``)
        retires at that same moment while the listing goes on."""
        request = requested.discovery
        if not isinstance(provider, DiscoveryResolution):
            raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.RESOLUTION, domain=Domain.REQUEST,
                                            retryability=Retryability.NEVER))
        candidate = TransferCandidate(record.resolvable.name or "", (request.endpoint,), provider_id=provider.descriptor.id,
                                      accepted_input_methods=request.accepted_input_methods,
                                      request_kind=record.resolvable.kind)
        candidate = replace(candidate, private_network_grant=self._lan_granted(
            candidate, await self._consented_lan_host(record)))
        subject = ExecutionSubject.of(candidate)
        executor = self.registry.executor_for_subject(subject)
        if not executor.capabilities.remote_discovery:
            raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.RESOLUTION, domain=Domain.EXECUTOR,
                                            retryability=Retryability.NEVER))
        scope = self._input_scope(candidate)
        family = scope.family if scope is not None else ""
        # The provider's depth reaches the executor only when it is deeper than
        # the directory itself, its limits only when it set any, and a content
        # read only when it asked for one, so a flat unlimited listing is
        # exactly the call it always was.
        tree = {"depth": request.depth} if request.depth != DiscoveryDepth.CURRENT else {}
        if request.limits != DiscoveryLimits():
            tree["limits"] = request.limits
        if request.content_limit is not None:
            tree["content_limit"] = request.content_limit
        # The request's own submission context (transfers.request_context), only when core holds one,
        # so a discovery with none is exactly the call it always was.
        held = await self._request_context(record.transfer_id)
        if held:
            tree["request_context"] = held
        try:
            for _attempt in range(EvidenceContext._MATCH_ATTEMPTS):
                used = submitted

                async def accepted():
                    await self._settle_input(record.transfer_id, used.token, accepted=True)
                    if challenge is not None and await self.challenges.accept_provider(challenge):
                        await self._aggregate(record.transfer_id)
                try:
                    outcome = await authenticated(executor.discover(subject, submitted, **tree), submitted, accepted)
                finally:
                    if submitted is not None:
                        submitted.discard()
                if not isinstance(outcome, InputRequirement):
                    if request.content_limit is not None and not (
                            isinstance(outcome, DiscoveryResult) and outcome.kind == RemoteObjectKind.FILE
                            and isinstance(outcome.content, bytes) and len(outcome.content) <= request.content_limit):
                        # A content read answers with the file's bytes, within
                        # the bound asked for, or not at all.
                        raise TransferError(self._error(Category.EXECUTOR_PROTOCOL_VIOLATION, Stage.RESOLUTION,
                                                        domain=Domain.EXECUTOR))
                    if submitted is not None and not submitted.accepted_by_transport:
                        await self._settle_input(record.transfer_id, submitted.token, accepted=True)
                    await self.challenges.record(record.transfer_id, "discovery_completed", family)
                    return outcome
                if submitted is not None and not submitted.accepted_by_transport:
                    await self._concluded_input(record.transfer_id, submitted, outcome, scope)
                resolution = await self._match_input(record.transfer_id, record.id, scope, outcome)
                if resolution.outcome == AuthOutcome.IDENTITY_CHANGED:
                    raise TransferError(self._error(Category.HOST_KEY_FAILURE, Stage.RESOLUTION, domain=Domain.SECURITY,
                                                    retryability=Retryability.NEVER))
                if resolution.outcome != AuthOutcome.SATISFIED:
                    return resolution.requirement or outcome
                submitted = resolution.submitted
            return outcome
        except TransferError as exc:
            await self.challenges.record(record.transfer_id, "discovery_failed", family)
            raise _ServerAnswer(exc) from exc

    @staticmethod
    def _file_manifest_root(record: RequestRecord, provider) -> bool:
        """A root request routed to a provider DP trusts for a neutral file
        manifest. This is the capability boundary only -- it says nothing about
        whether the interactive lifecycle is engaged; that policy has exactly one
        owner (``TransferRepository.ensure_selection_generation``)."""
        return (
            record.parent_id is None
            and Capability.FILE_MANIFEST in provider.descriptor.capabilities
        )

    async def _converge_root_observation_name(self, record: RequestRecord,
                                              observation: ProviderObservation | None) -> None:
        """THE acceptance of a bound provider's authoritative name for a ROOT request.

        A provider resolves the name of what it is preparing on its own
        schedule, so the fact can arrive with the first resolution, with any
        later observation while the resource is still preparing, once it is
        available, or on the reconciliation that follows a restart. Every one
        of those paths funnels through here, which is what makes ``torrents.name``
        converge on whichever observation actually carries the fact instead of
        depending on when it happened to arrive; it remains the one canonical
        root name, with no second store and no presentation-side repair.

        Two facts are deliberately not names: a member observation describes
        only itself and never renames the root it belongs to, and an empty
        name is the absence of a fact, which never overwrites what is stored.
        Provider-native placeholders for "not resolved yet" are normalized to
        that empty fact at their own provider's translation boundary.
        """
        if observation is None or record.parent_id is not None or not observation.name:
            return
        await self.repository.rename(record.transfer_id, safe_name(observation.name))

    async def _secure_root_selection(self, record: RequestRecord, provider, observation: ProviderObservation | None,
                                     *, resource=None):
        """THE post-binding lifecycle owner for a manifest-capable root: guarantee
        that a root which needs interactive file selection has its own current
        selection generation before anything can expand its manifest.

        Every path that binds a provider resource to a root funnels through this
        one method -- normal resolution (``_apply_resolution``), inventory
        adoption (``reconcile_inventory``) and, as the fail-closed materialization
        guard, every observation that could fan children out
        (``TransferEngine._observe_resource``: it is where restart reconciliation,
        provider recovery, failover, reuse and any future binding path all
        converge). The policy itself lives in the repository; this method only
        adds the capability boundary and never reads ``selection_mode``.
        """
        if observation is None or not self._file_manifest_root(record, provider):
            return SelectionAuthority()
        resource = resource or observation.resource
        if resource is None:
            return SelectionAuthority()
        return await self.repository.ensure_selection_generation(
            record, provider.descriptor.id, resource,
            available=(observation.state == ResourceState.AVAILABLE),
            file_manifest=observation.file_manifest, now=self.clock(),
        )

    async def _continue_provider_input(self, challenge: InputChallenge):
        if not await self.inputs.has(challenge) or not await self._live(challenge.transfer_id, admission=True):
            return
        records = await self.repository.requests(challenge.transfer_id)
        record = next((item for item in records if item.id == challenge.request_id), None)
        if record is None or record.state != "input_required":
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
            return
        submitted = None
        secrets = ()
        bound_provider_id = await self.repository.bound_route_provider(record.id)
        try:
            if not bound_provider_id or bound_provider_id != challenge.integration_id:
                raise TransferError(self._error(
                    Category.OWNERSHIP_CONFLICT, Stage.RESOLUTION, domain=Domain.LIFECYCLE,
                    retryability=Retryability.NEVER,
                ))
            provider = self.registry.provider_for_bound_continuation(bound_provider_id, record.resolvable)
            async with self._resolution_slot():
                if not await self._live(challenge.transfer_id, admission=True):
                    return
                submitted = await self._take_input(challenge, record.id, auth_scope(record.resolvable.payload),
                                                    record.resolvable.payload)
                if submitted is None:
                    return
                secrets = submitted.secret_values()
                resolvable = await self._with_context(record.transfer_id, record.resolvable, provider, record=record)
                if isinstance(provider, ProviderInputContinuation):
                    result = await provider.resolve_with_input(resolvable, submitted)
                    discovery_input = None
                else:
                    # A provider that asked core for discovery states its
                    # request again; the answer continues that discovery.
                    result = await provider.resolve(resolvable)
                    discovery_input = submitted
            attempt = ResolutionAttempt(challenge.operation_id, record.id, bound_provider_id, "input_required")
            if discovery_input is None:
                await self._settle_input(record.transfer_id, submitted.token, accepted=not result.input_required)
            return await self._apply_resolution(record, attempt, provider, result, challenge=challenge,
                                                submitted=discovery_input)
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=bound_provider_id or challenge.integration_id, domain=Domain.PROVIDER, stage=Stage.RESOLUTION, secrets=secrets)
            attempt = ResolutionAttempt(challenge.operation_id, record.id, bound_provider_id or challenge.integration_id, "input_required")
            accepted = await self.repository.resolution(attempt, ResolutionResult(ResourceState.UNKNOWN, error=error))
            await self.challenges.clear(challenge)
            if accepted is not None:
                await self._request_failure(record, error, attempts=record.attempts + 1)
        finally:
            if submitted:
                submitted.discard()

    async def _evidence_target(self, challenge: InputChallenge):
        """The still-current subject of an evidence challenge, or ``None``.

        Current means: the challenged request is still deciding its
        materialization (``InputChallengeStore.current``), the challenged
        candidate identity is still in that request's resolved candidate set
        (a newer resolution generation carries new identities), and the
        challenged integration is still the sampling capability selected for
        that candidate. Nothing else may authorize the submitted input."""
        record = next((item for item in await self.repository.requests(challenge.transfer_id)
                       if item.id == challenge.request_id), None)
        if record is None or record.state != "materializing":
            return None
        candidates = await self.repository.resolved_candidates(record.id)
        candidate = next((item for item in candidates if str(item.id) == challenge.operation_id), None)
        if candidate is None:
            return None
        # Fenced to the EXACT executor identity that raised the requirement:
        # if the core-selected claimant for this subject changed, the challenge
        # is stale and ordinary routing re-enters -- the submitted input never
        # moves to another executor.
        try:
            executor = self.registry.executor_for_subject(ExecutionSubject.of(candidate))
        except TransferError:
            return None
        capabilities = executor.capabilities
        if (executor.descriptor.id != challenge.integration_id or not capabilities.candidate_sampling
                or not capabilities.transient_input):
            return None
        return record, candidates, candidate, executor

    async def _evidence_input_required(self, record: RequestRecord, candidate: TransferCandidate,
                                       integration_id: str, requirement: InputRequirement) -> InputChallenge | None:
        """Durably ask for evidence input for one of ``record``'s own candidates.

        An answered challenge whose continuation still needs input for the
        same candidate is replaced (next generation, fenced on the exact
        current row); anything else starts a new challenge. A request that
        stopped being challengeable meanwhile simply stays held: the next
        ordinary decision re-evaluates it from current truth."""
        current = await self.challenges.current(record.transfer_id)
        try:
            if (current is not None and current.origin == InputOrigin.EVIDENCE and current.request_id == record.id
                    and current.operation_id == str(candidate.id) and current.integration_id == integration_id):
                reissued = self._evidence_reissued.pop(current.id, None)
                if reissued is not None and self._same_question(reissued, requirement):
                    # Already asked at the refusal: one question, one generation.
                    return current
                return await self.challenges.replace(current, requirement)
            asked = await self.challenges.wait_evidence(record.transfer_id, record.id, str(candidate.id),
                                                        integration_id, requirement)
        except InputSubmissionRejected:
            return None
        if asked is None:
            # Another question of the transfer is outstanding: this request
            # asks its own the moment that one retires.
            cycle = self._resolution_cycle
            if cycle is not None:
                cycle.held_behind.add(record.id)
        return asked

    async def _continue_evidence_input(self, challenge: InputChallenge):
        """Continue the SAME evidence acquisition with the submitted input --
        the answered question's authentication boundary, and nothing more.

        The input continues exactly the challenged candidate's acquisition --
        the request's authentication boundary for that candidate -- outside
        every cohort lock. The durable question follows the
        AUTHENTICATION outcome: the moment the challenged candidate accepts or
        refuses the answer, ``_answered_evidence_outcome`` clears or reissues
        it, and a requirement the candidate still has is asked as the next
        generation of the same question. The neutral evidence the answer
        acquired is kept for the request's next materialization decision,
        which the scheduler admits as ordinary work: equivalence, attach and
        allocation never run inside this continuation, so no other source's
        question ever waits behind them. The answer itself stays with the one
        authentication-input owner (lineage material, proven access) and
        reaches the writer admitted for the candidate from there; what this
        continuation borrowed is disposed of by ``_hand_off_proven``."""
        if not await self.inputs.has(challenge) or not await self._live(challenge.transfer_id, admission=True):
            return
        target = await self._evidence_target(challenge)
        if target is None:
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
            return
        record, candidates, candidate, executor = target
        # Evidence acquisition is not provider-resolution I/O.
        self._resolution_slot_released()
        submitted = await self._take_input(challenge, record.id, self._input_scope(candidate),
                                            self._input_address(candidate))
        if submitted is None:
            return
        secrets = submitted.secret_values()
        token = submitted.token
        if token is not None:
            self._evidence_answers[int(token)] = (challenge, candidate)
        context = EvidenceContext(inputs={str(candidate.id): submitted})
        submitted = None
        try:
            context.bind(_EvidenceAuth(self, record.transfer_id, await self._lineage(record.transfer_id, record.id),
                                       candidates, record))
            challenged = next(item for item in _normalized_candidates(record, candidates)
                              if str(item.id) == str(candidate.id))
            try:
                await context.fingerprint(executor, challenged)
            except Exception:
                pass  # kept in the context: the decision judges it like any failed acquisition
            found = context.requirement_for((challenged,))
            if found is not None:
                # Still asked for (a refusal's next generation, another method,
                # an identity): the same question asks it, never a second one.
                await self._evidence_input_required(record, *found)
            self._evidence_carried[record.id] = (record.transfer_id, context.carry())
            current = await self.challenges.current(challenge.transfer_id)
            if current is not None and current.id == challenge.id:
                # The transport could not judge the answer (no verdict): the
                # decision that follows judges the acquisition like any failed one.
                await self.challenges.clear(challenge)
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=challenge.integration_id, domain=Domain.EXECUTOR, stage=Stage.CANDIDATE_PREPARATION,
                secrets=secrets)
            await self.challenges.clear(challenge)
            await self._request_failure(record, error)
        finally:
            await self._hand_off_proven(record, context)
            if token is not None:
                self._evidence_answers.pop(int(token), None)
            await self._retire_unasked_reissue(challenge)

    async def _authentication_boundary(self, record: RequestRecord, routes, evidence: EvidenceContext) -> bool:
        """THE authentication boundary of one materialization decision.

        ``routes`` are the deciding request's OWN routes its decision will
        sample (``cohorts.own_routes_to_prove``). Those that may ask its
        operator are acquired here, OUTSIDE the transfer's cohort lock, into
        the decision's own ``evidence`` -- so the decision under the lock
        reads them and never acquires them twice, and a request's own question
        never waits behind another source's evidence, equivalence or attach
        work. Material the lineage holds answers first (``_EvidenceAuth``);
        the first route that yields usable evidence ends the boundary (the
        decision asks later only if it must). True when the request now waits
        on its own operator question: asked, or held behind the transfer's one
        outstanding question (``_evidence_input_required``)."""
        own = [item for item in routes if item.accepted_input_methods]
        for candidate in own:
            try:
                executor = self.registry.executor_for_subject(ExecutionSubject.of(candidate))
            except TransferError:
                continue
            capabilities = executor.capabilities
            if not capabilities.candidate_sampling or not capabilities.transient_input:
                continue
            # One source never has to admit two of this transfer's proof
            # connections at once (the rule ``mirrors.shared_evidence``
            # applies within one pair): sibling boundaries on one source take
            # turns; boundaries on different sources never wait for each other.
            lock = self._boundary_locks.setdefault((record.transfer_id, source_key(candidate)), asyncio.Lock())
            try:
                async with lock:
                    sample = await evidence.fingerprint(executor, candidate)
            except Exception:
                continue  # kept in the context: the decision judges it like any failed acquisition
            if isinstance(sample, ArtifactFingerprint) and sample.kind != FingerprintKind.UNAVAILABLE:
                # One of the request's own routes is reachable: the decision
                # has evidence to decide with, and asks only if it must.
                return False
        found = evidence.requirement_for(own)
        if found is None:
            return False
        candidate, integration_id, requirement = found
        await self._evidence_input_required(record, candidate, integration_id, requirement)
        return True

    async def _answered_evidence_outcome(self, submitted, *, accepted: bool, requirement=None) -> None:
        """THE durable consequence of an answered evidence question's
        authentication outcome, at the moment the challenged candidate
        established it (``EvidenceContext`` reports it through
        ``_EvidenceAuth.settle``). Accepted: the question is cleared --
        exactly its id and generation. Refused with a requirement that
        candidate may ask: the question is reissued as its next generation.
        Anything else -- material that answered no durable question, a
        question already replaced or retired -- changes nothing here. The
        material itself stays the decision's (``_hand_off_proven``)."""
        token = getattr(submitted, "token", None)
        answered = self._evidence_answers.pop(int(token), None) if token is not None else None
        if answered is None:
            return
        challenge, candidate = answered
        try:
            if accepted:
                await self.challenges.clear(challenge)
                # The transfer stops presenting the question now: its status
                # comes back from the one lifecycle aggregation owner.
                await self._aggregate(challenge.transfer_id)
            elif askable(candidate, requirement):
                replacement = await self.challenges.replace(challenge, requirement)
                self._evidence_reissued[replacement.id] = replacement
        except InputSubmissionRejected:
            return

    async def _retire_unasked_reissue(self, challenge: InputChallenge) -> None:
        """A question reissued at a refusal whose decision then ended without
        asking it (another answer proved the candidate meanwhile, or the
        request stopped deciding) no longer asks anything."""
        for identity in [key for key, item in self._evidence_reissued.items()
                         if item.transfer_id == challenge.transfer_id and item.operation_id == challenge.operation_id]:
            reissued = self._evidence_reissued.pop(identity)
            current = await self.challenges.current(challenge.transfer_id)
            if current is not None and current.id == reissued.id and current.generation == reissued.generation:
                await self.challenges.clear(reissued)
                await self.inputs.clear(reissued.id)

    @staticmethod
    def _same_question(challenge: InputChallenge, requirement: InputRequirement) -> bool:
        return (challenge.reason == requirement.reason and tuple(challenge.methods) == tuple(requirement.methods)
                and tuple(challenge.facts) == tuple(requirement.facts))

    async def _hand_off_proven(self, record: RequestRecord, evidence: EvidenceContext) -> None:
        """THE disposal of transient input one materialization decision used.

        Input that proved one of ``record``'s candidates -- answered through a
        challenge or matched from the lineage's USER_SUPPLIED material -- is
        handed, once, to the writer admitted for exactly that candidate: at
        once when this decision admitted it, or -- while the request is still
        deciding (an answered question's authentication boundary) -- kept in
        the broker's bounded one-shot handoff for the writer its decision may
        admit. The evidence (never the input) is retained with the canonical
        member, so a later mirror can compare against it after the input is
        gone, including across restarts. Everything else is discarded here."""
        # Neutral evidence a proof-only lease acquired for a peer's canonical
        # member is retained with that member; the lease itself is long gone.
        for candidate_id, proven in evidence.take_borrowed():
            await self.canonical.retain_evidence(candidate_id, proven)
        # Evidence an answer proved -- in this decision, or at the answered
        # question's authentication boundary -- is retained the same way.
        for candidate_id, proven in evidence.proven_items():
            await self.canonical.retain_evidence(candidate_id, proven)
        supplied = evidence.take_supplied()
        transfer = await self.repository.get(record.transfer_id)
        if transfer is not None and transfer.state in TERMINAL_TRANSFER_STATES:
            # This decision settled the transfer (it consolidated): its input
            # retires now through the one lifecycle owner -- an adopted
            # candidate's proven access passes to the adopting canonical owner.
            for _candidate_id, _executor_id, submitted in supplied:
                submitted.discard()
            await self._aggregate(record.transfer_id)
            return
        if not supplied:
            return
        artifact = next((item for item in await self.repository.artifacts(record.transfer_id)
                         if item.request_id == record.id), None)
        deciding = artifact is None and any(item.id == record.id and item.state == "materializing"
                                            for item in await self.repository.requests(record.transfer_id))
        for candidate_id, executor_id, submitted in supplied:
            if deciding or (artifact is not None and artifact.execution is None and artifact.candidates
                            and str(artifact.candidates[artifact.selected].id) == candidate_id):
                await self.inputs.hand_off(record.transfer_id, record.id, candidate_id, executor_id, submitted)
            else:
                submitted.discard()

    async def _observe_resource(self, record: RequestRecord):
        raise NotImplementedError("_observe_resource is implemented by transfers.engine.TransferEngine")

    async def _land_root_replacement(self, record: RequestRecord, candidates) -> bool:
        """A ROOT request that resolved again while candidates of its earlier
        route are still bound on canonical artifacts -- one root of a
        multi-source transfer whose provider an operator switched -- lands its
        new candidates in exactly those bindings' place through the canonical
        owner (``CanonicalOwnership.replace_root_candidates``), never by
        rebuilding an artifact other sources also supply. So does the one
        MEMBER of such a root when its new provider resolved the link through
        a copy of its own that it describes as a member (a cloud transfer):
        the member's resolution is the switched root's, and without its
        landing the file would stay held on the replaced candidate with
        nothing left to land it. Returns whether that
        decision is made (the caller decides nothing else for ``record``);
        ``False`` for every ordinary first materialization or rebuild. A
        replacement whose size contradicts an affected artifact's is the root's
        own failure (``SIZE_MISMATCH``), handled by the ordinary request
        failure: nothing of it is bound or selected.

        So is a ``"conflict"`` -- the replacement's issuing attempt has no
        durable provenance, so the canonical owner can bind none of it. It is
        not "decided": answering ``True`` would leave the root
        ``materializing`` with nothing landed, and every later cycle would
        meet the same refusal -- a silent livelock. It fails the root through
        the same ordinary request failure (``RECOVERY_FAILED``, BACKOFF), whose
        retry re-resolves it under a fresh attempt. ``"stale"`` is decided:
        the caller confirmed the root ``materializing`` under the cohort lock,
        so the owner's refusal means the transfer itself is settled
        (completed, consolidated, deleted or cancelled) -- there is nothing
        left for this resolution to decide or fail."""
        if record.parent_id is not None and not await self.repository.member_landing_possible(str(record.parent_id)):
            return False
        if not await self.repository.route_replacement_pending(str(record.parent_id or record.id)):
            return False
        outcome = await self.canonical.replace_root_candidates(record, _normalized_candidates(record, candidates))
        if outcome == "size_mismatch":
            raise TransferError(self._error(Category.SIZE_MISMATCH, Stage.CANDIDATE_PREPARATION,
                                            domain=Domain.INTEGRITY))
        if outcome == "conflict":
            raise TransferError(self._error(Category.RECOVERY_FAILED, Stage.CANDIDATE_PREPARATION,
                                            domain=Domain.RECONCILIATION, retryability=Retryability.BACKOFF))
        return outcome != "none"

    async def _materialize(self, record: RequestRecord, candidates, *, evidence: EvidenceContext | None = None):
        # Structural validity only: whether some executor can act on a
        # candidate is a claim over its subject, decided at dispatch.
        if any(not isinstance(candidate, TransferCandidate) or candidate.expected_bytes < 0 for candidate in candidates):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.CANDIDATE_PREPARATION))
        candidates = _normalized_candidates(record, candidates)
        transfer = await self.repository.get(record.transfer_id)
        if transfer is None:
            return
        relative = self._materialization_relative(record, candidates[0], transfer)

        existing = next((item for item in await self.repository.artifacts(record.transfer_id) if item.request_id == record.id), None)
        if existing and existing.candidates and all(item.name_unobserved for item in candidates):
            # Its provider obtained no authoritative name this time: no observation,
            # never evidence that it is now called something else. The
            # artifact keeps the name it already has, and with it its coordinate; a name
            # its provider did observe is followed as ever.
            kept = existing.candidates[0].name
            candidates = tuple(replace(item, name=kept) for item in candidates)
            relative = self._materialization_relative(record, candidates[0], transfer)
        if existing:
            # An artifact row carries HISTORY and current executable state. Its
            # durable target is the latter: when a new acquisition generation
            # rebuilds this member, the coordinate it will be written to comes
            # from the manifest truth that acquisition just obtained, derived
            # through the SAME destination owner a first materialization uses
            # -- never carried forward because a row happened to exist.
            #
            # Offering it is not applying it. The repository takes the new
            # coordinate only under the one condition it already re-queues an
            # artifact under -- released to ``unresolved`` with no execution
            # pointer -- so a completed artifact and a live writer both keep
            # their target, and retargeting is the same act as requeueing
            # rather than a second owner of the same column.
            #
            # An unchanged coordinate is the ordinary case and stays exactly
            # that: no lock, no conflict scan, no mutation.
            if str(destination(self.root, relative)).casefold() == str(existing.target).casefold():
                await self.repository.materialize(record, candidates, existing.target)
            else:
                async with self._paths_lock:
                    occupied = await self.repository.occupied_paths() - {str(existing.target).casefold()}
                    target = self._unique_target(record, relative, occupied)
                    await self.repository.materialize(record, candidates, str(target))
            # Rebuilt in place: its earlier candidates' bindings stop holding
            # current positions (the canonical owner's one correction).
            await self.canonical.realign_rebuilt(existing.id)
            return

        async def equivalent_proof(other_candidates):
            """The first pair proven individually equal (``shared_size``'s
            rule: only strong/full evidence may merge one artifact)."""
            for left in other_candidates:
                for right in candidates:
                    found = await shared_evidence(left, right, self.registry, evidence)
                    if found.proves_individual:
                        return found
            return None

        async def bound(primary, proof) -> bool:
            """Attach as a proven alternate, recorded exactly as the cohort
            owner records one (``recovered`` with the proving evidence kind):
            the disposition is written only by the attach that succeeded."""
            if not await self.canonical.attach(primary, record, candidates, proof.total_bytes):
                return False
            await _proof_disposition(record.id, "recovered", proof.kind, clear_retry=True, preserve_reason=True)
            return True

        async def plausibly_equivalent(other_candidates):
            """A pair nothing has proven either way yet, although proof was
            attempted and could still succeed -- never a proven distinction, a
            cheap pairing rejection or a structural absence of any proof."""
            for left in other_candidates:
                for right in candidates:
                    found = await shared_evidence(left, right, self.registry, evidence)
                    if found.unresolved_pairing and not found.proof_structurally_unavailable:
                        return True
            return False

        def canonical_key(item):
            return item.id, tuple(str(candidate.id) for candidate in item.candidates)

        def contender_key(item):
            contender, contender_candidates, _order = item
            return contender.id, tuple(str(candidate.id) for candidate in contender_candidates)

        while await self._live(record.transfer_id):
            existing = next((item for item in await self.repository.artifacts(record.transfer_id) if item.request_id == record.id), None)
            if existing:
                return

            canonicals = await self.canonical.equivalence_targets(record)
            canonical_keys = {canonical_key(item) for item in canonicals}
            # The cohort owner judged this request against no target at all
            # (it records a disposition whenever it decides against one).
            undecided = not await _disposition(record.id)
            for primary in canonicals:
                proof = await equivalent_proof(primary.candidates)
                if proof is None:
                    # A canonical artifact that appeared after the cohort
                    # decision and may be this very object: re-decide against
                    # it through the ordinary cohort semantics, never beside it.
                    # An owner whose recovery is exhausted has no writer to
                    # be beside (``cohorts._mapping``).
                    if undecided and primary.state != "error" and await plausibly_equivalent(primary.candidates):
                        return
                    continue
                if await bound(primary, proof):
                    return
                if not await self._live(record.transfer_id):
                    return
                existing = next((item for item in await self.repository.artifacts(record.transfer_id) if item.request_id == record.id), None)
                if existing:
                    return

            contenders = await self.canonical.lower_materializing(record)
            contender_keys = {contender_key(item) for item in contenders}
            restart = False
            for contender, contender_candidates, _order in contenders:
                proof = await equivalent_proof(contender_candidates)
                if proof is None:
                    # A lower contender still deciding may be this very
                    # object, and nothing can prove it either way yet (e.g.
                    # neither lineage holds validated input): no second writer
                    # beside it. This request stays materializing; its next
                    # decision meets the contender's canonical artifact through
                    # the ordinary cohort semantics. A contender already held
                    # (no writer will ever come of it) is never waited for.
                    if (await _disposition(contender.id) not in _HELD_DISPOSITIONS
                            and await plausibly_equivalent(contender_candidates)):
                        return
                    continue
                for _ in range(8):
                    await asyncio.sleep(0)
                    winner = next((item for item in await self.canonical.canonical_artifacts()
                                   if item.request_id == contender.id and item.candidates), None)
                    if winner is not None:
                        winner_proof = await equivalent_proof(winner.candidates)
                        if winner_proof is not None and await bound(winner, winner_proof):
                            return
                        if not await self._live(record.transfer_id):
                            return
                        restart = True
                        break
                    lower = await self.canonical.lower_materializing(record)
                    if not any(item[0].id == contender.id for item in lower):
                        restart = True
                        break
                if restart:
                    break
                return
            if restart:
                continue

            retry_snapshot = False
            async with self._paths_lock:
                fresh_canonicals = await self.canonical.equivalence_targets(record)
                fresh_contenders = await self.canonical.lower_materializing(record)
                fresh_canonical_keys = {canonical_key(item) for item in fresh_canonicals}
                fresh_contender_keys = {contender_key(item) for item in fresh_contenders}
                if (fresh_canonical_keys - canonical_keys) or (fresh_contender_keys - contender_keys):
                    retry_snapshot = True
                else:
                    occupied = await self.repository.occupied_paths()
                    target = self._unique_target(record, relative, occupied)
                    await self.repository.materialize(record, candidates, str(target))
                    return
            if retry_snapshot:
                continue

    @staticmethod
    def _materialization_relative(record: RequestRecord, candidate: TransferCandidate, transfer) -> str:
        """The download-root-relative coordinate of ``record``'s member: a
        collection member lives under its transfer's folder. The one member
        that IS its whole resource (``SourceEntry.whole_resource``) is a file,
        not a collection of one, so it has no folder; it is otherwise still a
        manifest child (its alternates still contend for one target).

        The folder is the one frozen at the transfer's first committed fan-out
        (``Transfer.collection_root``), never the display name a later provider
        observation renamed it to. Where existing placement implied no single
        folder, none is assumed: the member is held, nothing is moved."""
        relative = candidate.relative_path or candidate.name
        if record.parent_id and not (record.entry is not None and record.entry.whole_resource):
            if transfer.collection_root_conflict:
                raise TransferError(NormalizedError(
                    Domain.LOCAL_RESOURCE, Category.LOCAL_PATH_CONFLICT, Stage.CANDIDATE_PREPARATION,
                    retryability=Retryability.AFTER_RESOURCE_CHANGE))
            relative = str(Path(transfer.collection_root or safe_name(transfer.name)) / relative)
        return relative

    def _unique_target(self, record: RequestRecord, relative: str, occupied: set[str]) -> Path:
        """The ONE durable-coordinate rule, for a first materialization and for
        a rebuild alike: derive through the canonical destination owner, refuse
        a collection member that would collide with live work, and disambiguate
        a standalone payload. No caller constructs a path of its own."""
        target = destination(self.root, relative)
        if record.parent_id:
            if str(target).casefold() in occupied:
                raise TransferError(self._error(Category.LOCAL_PATH_CONFLICT, Stage.CANDIDATE_PREPARATION,
                    domain=Domain.LOCAL_RESOURCE, retryability=Retryability.AFTER_RESOURCE_CHANGE))
            return target
        original, index = target, 2
        while target.exists() or target.is_symlink() or str(target).casefold() in occupied:
            target = original.with_name(f"{original.stem} ({index}){original.suffix}")
            index += 1
        return target

    async def _retire_stale_materialization(self, artifact: Artifact) -> None:
        """Retire executable work superseded by a newer materialization
        authority (STALE admission, specification section 7.5) through the
        SAME re-resolution machinery already used whenever an artifact's
        candidate is no longer valid (``_plan_after_reconcile``'s
        "no current candidates" branch) -- never a selection-specific side
        path. The affected request alone is requeued; ordinary reconciliation
        reconstructs current authorized work from there.
        """
        await self.repository.artifact_state(artifact.id, "unresolved", release=True)
        await self.repository.retry_requests(artifact.transfer_id, request_id=artifact.request_id)

    async def _plan_material(self, artifact: Artifact, candidate: TransferCandidate, executor, work: ExecutionWork,
                             reason: str):
        """The artifact's current material truth and the continuation plan the
        next writer is offered: reconcile DP material with observable payload
        facts (FILE material only), then ask the one planner. Returns
        ``(state, facts, plan)``; ``facts`` is ``None`` for a collection."""
        # Read first: a queued artifact is planned on every admission attempt,
        # so an unchanged material row must cost no write transaction.
        state = await self.repository.material_state(artifact.id) or await self.repository.open_material_state(artifact)
        facts = None
        if work.materialization.kind == MaterializationKind.FILE:
            await self._discard_foreign_native_state(artifact, executor, work)
            facts = await asyncio.to_thread(payload_facts, work.materialization.target, state.valid)
            if state.valid or state.destination != work.materialization.target:
                state = await self.repository.reconcile_material(artifact.id, work.materialization.target,
                                                                 facts) or state
        elif state.members:
            member_facts = await asyncio.to_thread(self._member_facts, work.materialization.root, state)
            state = await self.repository.reconcile_material(artifact.id, str(artifact.target), None,
                                                             member_facts) or state
        plan = plan_continuation(state, candidate=candidate, executor_id=executor.descriptor.id,
                                 capabilities=executor.capabilities, reason=reason,
                                 discovered=await self._discovered_boundaries(executor, candidate, state))
        return state, facts, plan

    @staticmethod
    def _member_facts(root: str, state) -> dict:
        """Observed facts of every collection member DP holds material for; a
        member that is gone or no longer a plain file reads as missing."""
        facts = {}
        for member, valid in state.members:
            path = member_payload(root, member)
            facts[member] = payload_facts(path, valid) if path is not None else PayloadFacts(True, False)
        return facts

    async def _discovered_boundaries(self, executor, candidate: TransferCandidate, state) -> dict[str, int]:
        """``BOUNDARY_DISCOVERY``: ask the selected executor, for the concrete
        source, where it can continue exactly at or below each DP-valid prefix.
        An answer outside ``[0, prefix]``, a failure or a timeout retains
        nothing for that payload -- never more than DP holds valid."""
        if ContinuationCapability.BOUNDARY_DISCOVERY not in executor.capabilities.continuation:
            return {}
        prefixes = ([("", state.safe_prefix)] if candidate.materialization == MaterializationKind.FILE
                    else [(member, mat.contiguous_prefix(ranges)) for member, ranges in state.members])
        found = {}
        for member, prefix in prefixes:
            if prefix <= 0:
                continue
            try:
                async with asyncio.timeout(BOUNDARY_DISCOVERY_SECONDS):
                    boundary = await executor.continuation_boundary(ExecutionSubject.of(candidate), member, prefix)
            except Exception:
                boundary = 0
            valid_answer = isinstance(boundary, int) and not isinstance(boundary, bool) and 0 <= boundary <= prefix
            found[member] = boundary if valid_answer else 0
        return found

    async def preview_continuation(self, artifact: Artifact, candidate: TransferCandidate):
        """What the one planner would keep and discard if ``candidate`` wrote
        this artifact next -- read-only, nothing is created or reconciled.
        ``None`` when no executor can take the candidate. A source switch is
        always a fresh writer, so this is exactly what the switch keeps."""
        executor = self.registry.executor_for_subject(ExecutionSubject.of(candidate))
        if executor is None:
            return None
        state = await self.repository.material_state(artifact.id)
        if state is None:
            return None
        return plan_continuation(state, candidate=candidate, executor_id=executor.descriptor.id,
                                 capabilities=executor.capabilities, reason="user_candidate_switch",
                                 discovered=await self._discovered_boundaries(executor, candidate, state))

    async def writer_candidate(self, artifact: Artifact) -> TransferCandidate | None:
        """The candidate the artifact's current execution was admitted for --
        durable writer truth, which differs from the selected candidate only
        while a paused switch awaits Resume (``pending_source``)."""
        if artifact.execution is None:
            return None
        writer = await self.repository.previous_writer(artifact.id)
        if writer is None or writer.handle.attempt_id != artifact.execution.attempt_id:
            return None
        return writer.candidate

    async def pending_source(self, artifact: Artifact) -> tuple[TransferCandidate, int] | None:
        """A paused source switch Resume has not completed yet: the artifact's
        parked writer still serves its own candidate while another candidate
        is selected. ``(writer candidate, selected index)``; ``None`` when the
        writer serves the selected candidate (or a refresh descendant of it)."""
        current = await self.writer_candidate(artifact)
        if current is None or not artifact.candidates:
            return None
        return None if resolve_candidate_index(artifact, current) == artifact.selected else (current, artifact.selected)

    async def _discard_foreign_native_state(self, artifact: Artifact, executor, work: ExecutionWork) -> None:
        """A different executor is about to write this FILE artifact: the
        previous writer's private native state (a resume/control file) means
        nothing to it and is never translated. Discarded only when DownloadPulse
        owns it; the payload itself is untouched -- the plan governs it."""
        previous = await self.repository.previous_writer(artifact.id)
        if previous is None or previous.handle.executor_id == executor.descriptor.id or not previous.owned:
            return
        old_executor = self.registry.executor_for_handle(previous.handle)
        if old_executor is None or previous.candidate is None:
            return
        old_work = self._work(artifact, previous.candidate, previous.handle.attempt_id)
        if old_work.materialization != work.materialization:
            return
        try:
            await asyncio.to_thread(retire_native_state, self.root, old_work.materialization,
                                    self._footprint(old_executor, old_work))
        except (TransferError, OSError) as exc:
            logger.warning("previous executor native state could not be discarded transfer=%s artifact=%s: %s",
                           artifact.transfer_id, artifact.id, type(exc).__name__)

    async def _possessed(self, artifact: Artifact, candidate: TransferCandidate, work: ExecutionWork,
                         footprint: ExecutionFootprint, state=None, facts=None) -> bool:
        """THE possession rule: an artifact needs no execution only when
        DownloadPulse material already covers its whole known payload (and the
        payload still has exactly that length), or strong integrity evidence
        verifies the stable payload -- never because a file has the right
        length."""
        if state is None:
            state = await self.repository.material_state(artifact.id)
            if state is not None and work.materialization.kind == MaterializationKind.FILE:
                facts = await asyncio.to_thread(payload_facts, work.materialization.target, state.valid)
                state = await self.repository.reconcile_material(artifact.id, work.materialization.target,
                                                                 facts) or state
        if state is not None and state.complete and facts is not None and facts.exists \
                and facts.size == state.expected_size:
            return True
        return await adoptable_material(work.materialization, footprint, artifact.expected_bytes, candidate.integrity,
                                        delay=self.policy.adoption_stability_seconds)

    async def _checkpoint_material(self, artifact: Artifact, observed: ExecutionObservation, *,
                                   forced: str = "", ranges=None):
        """One material checkpoint of the current writer, in the only legal
        order: the writer already reported ``ranges`` completely written, the
        payload is then flushed to stable storage, and only after that does
        DownloadPulse durably commit -- fenced to this writer and material
        generation. Nothing is committed when durability cannot be proven."""
        if artifact.execution is None:
            return None
        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
        if candidate is not None and candidate.materialization == MaterializationKind.COLLECTION:
            return await self._checkpoint_members(artifact, observed, forced=forced, members=ranges)
        ranges = observed.material if ranges is None else ranges
        if ranges is None or candidate is None or candidate.materialization != MaterializationKind.FILE:
            return None
        facts = await asyncio.to_thread(flush_payload, artifact.target)
        if facts is None:
            return None
        self._material_checkpoints[observed.handle.attempt_id] = self.clock()
        return await self.repository.commit_material(observed.handle, ranges, facts, now=self.clock(), forced=forced)

    async def _checkpoint_members(self, artifact: Artifact, observed: ExecutionObservation, *, forced: str,
                                  members=None):
        """The same checkpoint, per member file of a COLLECTION artifact: each
        reported member is flushed, then committed under the one writer fence.
        A member path that is not a plain file beneath the collection root is
        refused. Returns the committed ranges per member, or ``None``."""
        members = observed.member_material if members is None else members
        if not members:
            return None
        root = str(artifact.target)
        committed = {}
        self._material_checkpoints[observed.handle.attempt_id] = self.clock()
        for member, ranges in members:
            path = await asyncio.to_thread(member_payload, root, member)
            facts = await asyncio.to_thread(flush_payload, path) if path is not None else None
            if facts is None:
                continue
            added = await self.repository.commit_material(observed.handle, ranges, facts, now=self.clock(),
                                                          forced=forced, member=member)
            if added is None:
                return None  # the fence refused this writer: nothing more from it
            committed[member] = added
        return committed

    async def _quiesce_and_checkpoint(self, artifact: Artifact, executor, observed: ExecutionObservation, *,
                                      boundary: str) -> tuple[ExecutionObservation, str, bool]:
        """Graceful quiesce, then the forced checkpoint of a writer about to be
        fenced, parked or handed off. Native quiesce is an optimization an
        executor may declare; it is bounded by the graceful stop timeout and no
        executor holds the lifecycle beyond it. On timeout nothing further is
        checkpointed -- the writer's uncommitted work stays UNKNOWN. Returns
        the latest accepted observation, how the writer stopped, and whether
        the forced checkpoint was durably committed."""
        mode = "stopped" if observed.stopped else "forced"
        if (observed.resumable and ContinuationCapability.NATIVE_QUIESCE in executor.capabilities.continuation
                and observed.state != ExecutionState.PAUSED
                and ExecutionControl.PAUSE in self._controls(executor, observed)):
            try:
                async with asyncio.timeout(max(1.0, float(self.policy.graceful_stop_timeout))):
                    quiesced = await executor.pause(observed.handle)
            except TimeoutError:
                return observed, "timeout", False
            except Exception:
                quiesced = None
            if quiesced is not None:
                try:
                    observed = await self._accept_observation(observed.handle, quiesced)
                except TransferError:
                    pass
        if observed.state == ExecutionState.PAUSED:
            mode = "graceful"
        committed = False
        if observed.reports_material and observed.state != ExecutionState.SUCCEEDED:
            committed = await self._checkpoint_material(artifact, observed, forced=boundary) is not None
        return observed, mode, committed

    async def _pause_writer(self, artifact: Artifact) -> NormalizedError | None:
        """DownloadPulse Pause of one artifact's writer, through the one writer
        retirement every replacement uses: quiesce, forced checkpoint, fence.
        Afterwards no writer is authorized to make acquisition progress; the
        artifact's material stays exactly as committed. Returns an error only
        when the writer's stop could not (yet) be proven -- the durable pause
        intent still stands and convergence retries."""
        if artifact.execution is None:
            return None
        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
        retired = await retire_writer(self, artifact, candidate, artifact, candidate, boundary="pause", park=True)
        if retired.reason in {"writer_already_succeeded", "writer_start_in_flight"}:
            # Completion, or a start whose dispatcher will fence it against
            # this very intent when its acknowledgement lands: nothing failed.
            return None
        if retired.reason:
            return self._error(Category.RECONCILIATION_FAILED, Stage.EXECUTION, domain=Domain.RECONCILIATION,
                               retryability=Retryability.BACKOFF)
        if retired.retirement != "parked":
            await self.repository.detach_retired_writer(artifact.id, artifact.execution.attempt_id, state="paused")
        return None

    async def _retire_lost_writer(self, artifact: Artifact, observed: ExecutionObservation,
                                  *, prior_states: frozenset) -> bool:
        """A writer whose native job is found gone where that is expected, so
        it is not handed to recovery as an orphan (no backoff). Two cases, by
        the durable state the writer last had (``prior_states``, read before
        this observation is recorded):

        * PAUSED -- a writer Pause parked, of an executor that keeps no paused
          job across its own restart: its material was checkpointed when it
          parked, so it lost nothing DownloadPulse owns, and no failure is
          counted;
        * any nonterminal state, at startup reconciliation -- the writer of
          the previous process, whose executor no longer holds the job. It is
          rebuilt from the material startup reconciliation just established,
          as the post-backoff orphan path would rebuild it, minus the backoff
          wait. The rebuild still counts one failure against the source's
          no-progress budget (``TransferEngine._plan_after_reconcile``), so a
          normal restart resumes at once while a crash loop around one writer
          that never progresses ends, once that budget is spent, where any
          spent budget ends (Requires attention). An executor whose first
          answer after its restart is UNKNOWN never reaches here.

        The absence is recorded and the writer detached exactly as Pause
        detaches a writer it retired outright; the next start plans from
        DownloadPulse material alone. Applies only to the artifact's current
        writer. Returns whether it did."""
        if observed.state != ExecutionState.ABSENT:
            return False
        prior = await self.repository.previous_writer(artifact.id)
        if (prior is None or prior.handle.attempt_id != observed.handle.attempt_id
                or ExecutionState(prior.state) not in prior_states):
            return False
        await self.repository.execution(observed)
        transfer = await self.repository.get(artifact.transfer_id)
        paused = bool(transfer and transfer.paused) or await self.repository.globally_paused()
        return await self.repository.detach_retired_writer(
            artifact.id, observed.handle.attempt_id, state="paused" if paused else "queued")

    async def _retire_stale_writer(self, artifact: Artifact, executor,
                                   observed: ExecutionObservation) -> ExecutionObservation:
        """A parked writer whose material generation went stale is never
        resumed: it is retired through the one writer retirement, and the next
        admission plans portably from DownloadPulse material alone."""
        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
        retired = await retire_writer(self, artifact, candidate, artifact, candidate, boundary="stale_material")
        if retired.reason:
            return ExecutionObservation(artifact.execution, ExecutionState.UNKNOWN, observed.progress, self._error(
                Category.RECONCILIATION_FAILED, Stage.EXECUTION, domain=Domain.RECONCILIATION,
                retryability=Retryability.BACKOFF))
        await self.repository.detach_retired_writer(artifact.id, artifact.execution.attempt_id, state="queued")
        return ExecutionObservation(artifact.execution, ExecutionState.CANCELLED)

    async def free_execution_slots(self) -> int:
        """Execution slots free now, by the one admission occupancy count."""
        return max(0, max(1, self.policy.max_active_executions)
                   - await self.repository.occupied_execution_slots(self.clock()))

    def _outranked(self, transfer) -> bool:
        """A higher-ranked transfer already waited for capacity this pass,
        so a free slot is its turn, never ``transfer``'s."""
        return (transfer is not None and self._waiting_rank is not None
                and self._waiting_rank < (-int(transfer.priority or 0), int(transfer.id)))

    def _waits_for_capacity(self, transfer) -> None:
        if transfer is not None:
            rank = (-int(transfer.priority or 0), int(transfer.id))
            self._waiting_rank = rank if self._waiting_rank is None else min(self._waiting_rank, rank)

    async def _displace_for(self, transfer, artifact: Artifact, occupied: int) -> None:
        """(Its order-dependent inputs are the ones ``manual_queue_move.widens_promoted_displacement``
        keeps unchanged for a browser's rearrangement, AUDIT-1.0.16 N-13: a new one belongs there too.)

        Called by the real capacity check, under the admission lock, once
        ``artifact`` is proven to wait for nothing but a slot: if its transfer
        holds the operator's queue promotion, the writers ranked below it, by
        current rank and actual occupancy, that yield it their slots
        (``manual_queue_move.displaced``), a restart only for an attempt the
        operator confirmed; a restart it would need that nobody confirmed is
        reported (``restart_consent_ids``), never made. The pass walks the
        queue in order, so every capacity-only waiter ranked above it is
        already known and every selected writer is reached later in this same
        pass. A transfer without a promotion -- any ordinary submission --
        displaces nothing."""
        promotion = await self.repository.queue_promotion(transfer.id)
        queue = await self.repository.queue()
        if promotion is None or transfer.id not in queue:
            return
        rank = {member: index for index, member in enumerate(queue)}
        owners = await self.repository.artifact_transfers(self._capacity_only_blocked)
        capacity = max(1, self.policy.max_active_executions)
        victims, _unmet, withheld = displaced(
            await self.repository.queue_writers(), rank, transfer.id,
            wanted=sum(1 for owner in owners.values() if owner in rank and rank[owner] <= rank[transfer.id]),
            free=max(0, capacity - occupied), capacity=capacity, executor_of=self.registry.executors.get,
            restartable=frozenset(promotion.get("restart") or ()), releasing=frozenset(self._yielding))
        for victim in victims:
            self._yielding[victim["attempt_id"]] = {
                "for": transfer.id, "artifact": artifact.id, "resumable": victim["kind"] == "resumable"}
        if withheld:
            self._restart_consent[transfer.id] = frozenset(writer["attempt_id"] for writer in withheld)

    async def _yield_due(self, artifact: Artifact, observed: ExecutionObservation, owed: dict) -> bool:
        """Whether a writer selected this pass yields its slot now. Re-checked
        from current truth immediately before the native interruption, under
        the admission lock: the promoted transfer still holds its promotion
        and ranks above this writer's transfer, and its waiting artifact is
        still dispatch-eligible -- live, not paused, not globally paused,
        admission permitted, still queued with no writer and its retry due,
        no outstanding executor question, materialization authorized, its
        candidate unexpired. The writer is acquiring, not finalizing, and one
        that would lose acquired progress is an attempt the operator
        confirmed. Anything else leaves it running; the promotion stands."""
        if observed.state == ExecutionState.RUNNING and not observed.activity.network_active:
            return False                              # finalizing or between connections
        async with self._dispatch_lock:
            beneficiary = await self.repository.get(owed["for"])
            victim = await self.repository.get(artifact.transfer_id)
            promotion = await self.repository.queue_promotion(owed["for"])
            if (promotion is None or beneficiary is None or victim is None or not self.dispatch_permitted
                    or not await self._live(beneficiary.id, admission=True)
                    or (-int(beneficiary.priority or 0), beneficiary.id) >= (-int(victim.priority or 0), victim.id)):
                return False
            if (not owed["resumable"] and observed.state == ExecutionState.RUNNING
                    and artifact.execution.attempt_id not in (promotion.get("restart") or ())):
                return False                          # a restart nobody confirmed
            waiting = await self._current_artifact(beneficiary.id, owed["artifact"])
            if (waiting is None or waiting.state != "queued" or waiting.execution is not None
                    or waiting.retry_at > self.clock() or not waiting.candidates):
                return False
            challenge = await self.challenges.current(beneficiary.id)
            if challenge is not None and challenge.origin == InputOrigin.EXECUTOR:
                return False
            candidate = waiting.candidates[waiting.selected]
            if self._candidate_past_expiry(candidate):
                return False
            admission = await self.repository.materialization_authorization(waiting)
            return admission.kind == MaterializationAdmissionKind.PROCEED

    async def _yield_writer(self, artifact: Artifact, executor, observed: ExecutionObservation) -> ExecutionObservation:
        """A writer yields its execution slot to an operator-promoted transfer
        through the one writer retirement -- quiesce, forced checkpoint, fence
        -- and its artifact waits queued for its next turn, keeping exactly
        the material the checkpoint committed. Never a pause intent. A stop
        that is not proven leaves the slot occupied; the promotion stands, so
        a later pass selects the writer again."""
        attempt_id = artifact.execution.attempt_id
        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
        retired = await retire_writer(self, artifact, candidate, artifact, candidate, boundary="preemption")
        if retired.reason:
            return observed
        await self.repository.detach_retired_writer(artifact.id, attempt_id, state="queued")
        return ExecutionObservation(artifact.execution, ExecutionState.CANCELLED)

    async def checkpoint_live_material(self, boundary: str) -> int:
        """Forced checkpoint of every live writer's reported material at a
        clean lifecycle boundary (an executor about to stop cleanly). Returns
        how many writers committed. A writer that cannot be observed commits
        nothing -- its uncommitted work simply stays UNKNOWN."""
        committed = 0
        for attempt in await self.repository.live_executions():
            executor = self.registry.executor_for_handle(attempt.handle)
            if executor is None or ContinuationCapability.EXPORT_MATERIAL_RANGES not in executor.capabilities.continuation:
                continue
            try:
                observed = await self._observe_execution(executor, attempt.handle)
            except TransferError:
                continue
            artifact = await self._current_artifact(attempt.transfer_id, attempt.artifact_id)
            if (not observed.reports_material or artifact is None or artifact.execution is None
                    or artifact.execution.attempt_id != attempt.handle.attempt_id):
                continue
            if await self._checkpoint_material(replace(artifact, execution=observed.handle), observed,
                                               forced=boundary) is not None:
                committed += 1
        return committed

    async def release_writers(self, boundary: str) -> tuple:
        """Release every remaining writer at a whole-state boundary (the state
        a restore is about to replace), after the durable global pause.

        Each writer goes through the ONE writer retirement -- quiesce, forced
        checkpoint, fence -- exactly as Pause does, except that nothing is left
        parked: a parked native job is cancelled by its own executor too. The
        artifact is detached as ``paused``, its DP-valid material stays as
        committed, and the logical transfer is never cancelled. Afterwards the
        remaining authorized writers are re-observed through their executors;
        the returned attempts are the ones still not proven stopped."""
        terminal = {ExecutionState.SUCCEEDED, ExecutionState.FAILED, ExecutionState.CANCELLED, ExecutionState.ABSENT}
        for attempt in await self.repository.live_executions():
            artifact = await self._current_artifact(attempt.transfer_id, attempt.artifact_id)
            if (artifact is None or artifact.execution is None
                    or artifact.execution.attempt_id != attempt.handle.attempt_id):
                continue
            candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
            retired = await retire_writer(self, artifact, candidate, artifact, candidate, boundary=boundary)
            if not retired.reason:
                await self.repository.detach_retired_writer(artifact.id, attempt.handle.attempt_id, state="paused")
        residue = []
        for attempt in await self.repository.live_executions():
            executor = self.registry.executor_for_handle(attempt.handle)
            if executor is None:
                residue.append(attempt)
                continue
            try:
                observed = await self._observe_execution(executor, attempt.handle)
            except TransferError:
                residue.append(attempt)
                continue
            if observed.state not in terminal:
                residue.append(attempt)
        return tuple(residue)

    def _material_checkpoint_due(self, attempt_id: str) -> bool:
        last = self._material_checkpoints.get(attempt_id)
        return last is None or self.clock() - last >= max(1.0, float(self.policy.material_checkpoint_interval))

    async def _dispatch(self, artifact: Artifact, *, retry_from: ExecutionHandle | None = None,
                        reason: str = "admission"):
        try:
            # Universal execution-admission invariant (DP 1.0.12 canonical
            # architecture correction, Workstream A): stops before ANY
            # executor side effect -- validate_target, prepare(), native
            # allocation, capacity accounting, retry consumption, candidate
            # expiry/refresh -- whenever the artifact's owning request is not
            # durably authorized for the CURRENT materialization generation.
            # HOLD is ordinary waiting state: no mutation, no error; the
            # existing scheduler/reconciliation cadence alone retries once
            # commitment becomes durable.
            # A source an operator switched that then failed on its new route
            # leaves nothing to land: the artifact takes that root's error
            # instead of waiting held, unseen, for a landing that cannot come.
            # A bound candidate is in error (an operator Retry's new routing
            # campaign of the root lands in its place, or a candidate switch
            # recovers it); a sole-source artifact waits ``unresolved`` with
            # that error, so the root's re-resolution rebuilds it in place.
            failure = await self.repository.route_replacement_failure(artifact.id)
            if failure is not None:
                error, bound = failure
                await self.repository.artifact_state(artifact.id, "error" if bound else "unresolved", error=error)
                await self._aggregate(artifact.transfer_id)
                return
            admission = await self.repository.materialization_authorization(artifact)
            if admission.kind == MaterializationAdmissionKind.HOLD:
                self._count("held")
                return
            if admission.kind == MaterializationAdmissionKind.STALE:
                self._count("stale")
                await self._retire_stale_materialization(artifact)
                return
            candidate = artifact.candidates[artifact.selected]
            executor = self.registry.executor_for_subject(ExecutionSubject.of(candidate))
            # The attempt identity is allocated FIRST so the work, its
            # footprint, the request, prepare() and the durable prepared
            # execution are all the same attempt. An executor whose native
            # transient material is attempt-scoped can therefore name it from
            # the very first evaluation, and the admission/materialization
            # checks below see those real paths rather than an empty set.
            attempt_id = artifact.execution.attempt_id if artifact.execution else new_identity()
            work = self._work(artifact, candidate, attempt_id)
            footprint = self._footprint(executor, work)
            state, facts, plan = await self._plan_material(artifact, candidate, executor, work, reason)
            if await self._possessed(artifact, candidate, work, footprint, state, facts):
                await self.repository.artifact_state(artifact.id, "completed")
                return
            if self._candidate_past_expiry(candidate):
                error = self._error(Category.CANDIDATE_EXPIRED, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                    retryability=Retryability.AFTER_RERESOLUTION)
                await self._schedule_refresh(artifact, error)
                return
            try:
                executable = await self._executable_candidate(artifact, candidate)
            except ProviderIssuancePending as pending:
                await self._hold_issuance_preparation(artifact, candidate, pending)
                return
            except TransferError as exc:
                # Fresh material could not be issued now: the ordinary
                # candidate refresh/recovery path owns the retry. A provider's
                # refusal of THIS dispatch is a new failure occurrence of its
                # own, though no execution exists yet.
                await self._schedule_refresh(
                    artifact, exc.error,
                    refused_candidate=str(candidate.id) if isinstance(exc, ProviderIssuanceRefusal) else None)
                return
            if executable is None:
                # No longer the artifact's current candidate for its current
                # request (a route replacement's fan-out or a newer resolution
                # replaced it): nothing is prepared, nothing fails -- the
                # request's own resolution brings the current one.
                self._count("stale")
                return
            if executable is not candidate:
                work = self._work(artifact, executable, attempt_id)
            request = ExecutionRequest(work, attempt_id, continuation=plan,
                                       context=await self._request_context(artifact.transfer_id))
            prepared = executor.prepare(request)
            if isinstance(prepared, InputRequirement):
                if not executor.capabilities.transient_input:
                    raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.QUEUE, domain=Domain.REQUEST, retryability=Retryability.NEVER))
                if await self.challenges.current(artifact.transfer_id) is not None:
                    # One question at a time: held unasked until it retires.
                    await self.repository.artifact_state(artifact.id, "input_required")
                    return
                await self.challenges.wait_executor(artifact, executor.descriptor.id, request.attempt_id, prepared)
                return
            self._require_prepared(prepared, executor.descriptor.id, request.attempt_id)
            handle = prepared
            native_retry = retry_from is not None and await self._native_retry_available(executor, retry_from)
            submitted = None
            async with self._dispatch_lock:
                # Close the TOCTOU window (specification section 7.4):
                # revalidate the same authority immediately before the
                # irreversible native commitment below. A HOLD/STALE
                # transition after the check above is caught here; retirement
                # itself happens on the next ordinary dispatch attempt rather
                # than while holding this lock.
                revalidation = await self.repository.materialization_authorization(artifact)
                if revalidation.kind != MaterializationAdmissionKind.PROCEED:
                    return
                if not self.dispatch_permitted or not await self._live(artifact.transfer_id, admission=True):
                    return
                # Section 13: exclude this artifact's own (if any) continuation
                # reservation from the count -- it is the artifact entitled to
                # consume it, not an unrelated competitor for it.
                occupied = await self.repository.occupied_execution_slots(
                    self.clock(), exclude_artifact_id=artifact.id,
                )
                transfer = await self.repository.get(artifact.transfer_id)
                if occupied >= max(1, self.policy.max_active_executions) or self._outranked(transfer):
                    # Positive evidence (Section 9): target validated, not an
                    # already-stable completed payload, candidate not
                    # expired, executor.prepare() succeeded with no
                    # InputRequirement, storage/pause admission already
                    # confirmed above -- capacity (or a free slot that is a
                    # higher-ranked waiting transfer's turn) is the ONLY
                    # remaining reason this artifact did not dispatch.
                    self._capacity_only_blocked.add(artifact.id)
                    self._waits_for_capacity(transfer)
                    await self._displace_for(transfer, artifact, occupied)
                    return
                # Global bandwidth admission: under a finite global cap the
                # executor's assigned ceiling is proven (existing shares shrunk
                # first) before its native acquisition may begin.
                if not await self.runtime.admit(executor):
                    return
                if not await self.repository.prepare_execution(
                        artifact, handle,
                        target_initially_absent=material_initially_absent(work.materialization, footprint),
                        continuation=plan):
                    return
                # Input that already proved this exact candidate's evidence
                # starts the writer admitted for it, once, through the
                # existing continuation -- still inside this admission lock,
                # which every pause-intent write also takes. A pause therefore
                # lands strictly before admission (the handoff stays with the
                # broker until the next admission) or strictly after the native
                # start (the input was consumed); never in between. The broker
                # hands input only to the exact executor identity it was proven
                # for: admitting any other claimant discards it. The executor
                # still enforces its own security facts.
                submitted = await self.inputs.take_handoff(
                    artifact.transfer_id, artifact.request_id, str(candidate.id), executor.descriptor.id,
                )
                if submitted is not None and not executor.capabilities.transient_input:
                    submitted.discard()
                    submitted = None
                if submitted is None and executor.capabilities.transient_input and not native_retry:
                    # Otherwise input this lineage already validated for the
                    # candidate's scope (e.g. by the core-run discovery that
                    # classified it) starts the writer, instead of a start
                    # without it that could only fail and be recovered.
                    submitted = await self.inputs.writer_input(
                        artifact.transfer_id, artifact.request_id, str(candidate.id),
                        await self._lineage(artifact.transfer_id, artifact.request_id),
                        self._input_scope(candidate), candidate.accepted_input_methods,
                    )
                    if submitted is None and candidate.accepted_input_methods:
                        # A candidate this canonical artifact adopted from
                        # another lineage (consolidation) carries the access
                        # its own transport accepted -- exactly that access,
                        # fenced by the candidate's durable provenance.
                        submitted = await self._adopted_input(artifact, candidate)
                if submitted is not None:
                    try:
                        observed = await self._start_converged(executor, request, handle,
                                                             lambda ready: executor.start_with_input(ready, handle, submitted))
                    except Exception as exc:
                        observed = ExecutionObservation(handle, ExecutionState.UNKNOWN,
                            error=unknown_failure(exc, integration_id=executor.descriptor.id, domain=Domain.EXECUTOR,
                                                  stage=Stage.QUEUE, secrets=submitted.secret_values()))
                    finally:
                        submitted.discard()
            if submitted is None:
                try:
                    if native_retry:
                        # Core already decided this same-candidate retry and
                        # fenced the previous attempt; the executor may carry
                        # its native state into the new, durably prepared one.
                        observed = await self._start_converged(executor, request, handle,
                                                             lambda ready: executor.retry_from(ready, handle, retry_from))
                    else:
                        observed = await self._start_converged(executor, request, handle, lambda ready: executor.start(ready, handle))
                except Exception as exc:
                    observed = ExecutionObservation(handle, ExecutionState.UNKNOWN,
                        error=unknown_failure(exc, integration_id=executor.descriptor.id, domain=Domain.EXECUTOR, stage=Stage.QUEUE))
            self._record_admission(observed)
            current = next(item for item in await self.repository.artifacts(artifact.transfer_id) if item.id == artifact.id)
            await self._execution_result(current, executor, observed)
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc, integration_id="", domain=Domain.INTERNAL, stage=Stage.QUEUE)
            await self.repository.artifact_state(artifact.id, "error", error=error)

    async def _executable_candidate(self, artifact: Artifact, candidate: TransferCandidate) -> TransferCandidate | None:
        """THE transient execution-material boundary.

        A candidate whose endpoint is transient execution material carries, in
        durable state, only the fact (``codec``): its address never was and
        never will be stored. Immediately before an execution the bound
        provider's ordinary refresh contract regenerates it from the
        candidate's durable refresh identity -- validated exactly as any
        provider output is (``_authoritative_provider_result``) -- and the
        fresh material lives only in this execution's in-memory request. The
        durable artifact, its candidates and the prepared execution row keep
        the durable form. Any other candidate is returned unchanged.

        The request the provider is handed is the one that ISSUED the
        candidate: its canonical origin when the candidate is bound to the
        artifact (``CanonicalOwnership.bound_origin`` -- e.g. a sibling root's
        member contributing a source of this file), else the artifact's own
        request. A provider's refresh contract regenerates material only for
        a request it issued.

        ``None`` when the candidate is no longer the artifact's current one
        for that request (``TransferRepository.candidate_current``, checked
        against exactly the request its provider would be handed): a
        provider is never asked to issue material for a member another
        provider's candidate replaced it with."""
        transient = any(endpoint.transient and not endpoint.address for endpoint in candidate.endpoints)
        record = None
        if transient:
            origin = await self.canonical.bound_origin(artifact, candidate)
            record = origin.request if origin is not None else next(
                (item for item in await self.repository.requests(artifact.transfer_id)
                 if item.id == artifact.request_id), None)
            if record is None:
                raise TransferError(self._candidate_expired())
        if not await self.repository.candidate_current(artifact, candidate, record.resolvable if record else None):
            return None
        if not transient:
            return candidate
        try:
            return await self._issued_material(candidate, await self._with_context(record.transfer_id, record.resolvable),
                                               lan_host=await self._consented_lan_host(record),
                                               artifact_id=artifact.id)
        except ProviderIssuancePending as pending:
            pending.record = record
            raise

    def _candidate_expired(self) -> NormalizedError:
        return self._error(Category.CANDIDATE_EXPIRED, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                           retryability=Retryability.AFTER_RERESOLUTION)

    async def _issued_material(self, candidate: TransferCandidate, request: TransferRequest, *,
                               lan_host: str = "", artifact_id: int | None = None) -> TransferCandidate:
        """``candidate`` with fresh transient execution material issued by its
        bound provider's refresh contract for ``request``, validated exactly as
        any provider output is -- for an execution (``_executable_candidate``)
        or for one evidence decision's bounded sample (``_EvidenceAuth``).
        In memory only; the caller never persists what this returns.

        Every failure once the provider has been asked is its answer to this
        one request (``ProviderIssuanceRefusal``); a provider unable to issue
        at all is core's own finding (a plain ``TransferError``).

        Every issuance passes the provider quota gate first
        (``TransferRepository.quota_issuance``): an issuance for pending work
        (``artifact_id``) spends a due hold's one requalification turn; one
        for no artifact (an evidence sample) never asks while a hold is
        current. A blocked issuance never reaches the provider: it is core's
        own finding, so it neither renews nor clears a hold."""
        expired = self._candidate_expired()
        provider = self.registry.providers.get(candidate.provider_id)
        if not isinstance(provider, CandidateRefresh):
            raise TransferError(expired)
        if await self.repository.quota_issuance(
                self._quota_keys(candidate), artifact_id, self.clock(),
                requalify_seconds=self.policy.quota_requalify_seconds,
                lease_seconds=self.policy.quota_probe_lease_seconds) is not None:
            self._count("quota_held")
            raise TransferError(NormalizedError(
                Domain.PROVIDER, Category.PROVIDER_UNAVAILABLE, Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.BACKOFF, origin=Origin.CORE, integration_id=candidate.provider_id))
        self._count("refreshes")
        asked = time.monotonic()
        asked_at = self.clock()
        refusal = None
        try:
            result = self._authoritative_provider_result(
                provider.descriptor.id, await provider.refresh(replace(candidate, refresh_request=request)),
                request_kind=request.kind, lan_host=lan_host)
        except TransferError as exc:
            refusal = ProviderIssuanceRefusal(exc.error)
            refusal.__cause__ = exc
        except Exception as exc:
            refusal = ProviderIssuanceRefusal(unknown_failure(
                exc, integration_id=provider.descriptor.id, domain=Domain.PROVIDER,
                stage=Stage.CANDIDATE_PREPARATION))
        finally:
            self._count("refresh_time", time.monotonic() - asked)
        if refusal is None and result.error:
            refusal = ProviderIssuanceRefusal(result.error)
        if refusal is None and self._refresh_preparing_answer(provider, result):
            if artifact_id is not None:
                # The provider legitimately prepares this material over time:
                # handed to core's refresh preparation, never waited for here.
                raise ProviderIssuancePending(result)
            # No artifact to carry the preparation (an evidence sample): the
            # material is not available now.
            refusal = ProviderIssuanceRefusal(NormalizedError(
                Domain.RESOLUTION, Category.RESOLUTION_TEMPORARILY_FAILED, Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.BACKOFF, origin=Origin.CORE, integration_id=provider.descriptor.id))
        fresh = result.candidates[0] if refusal is None and result.candidates else None
        if refusal is None and (fresh is None or not fresh.endpoints
                                or not all(endpoint.address for endpoint in fresh.endpoints)
                                or (fresh.expires_at is not None and fresh.expires_at <= self.clock())):
            refusal = ProviderIssuanceRefusal(expired)
        if refusal is not None:
            self._count("refresh_failed")
            await self._record_quota_refusal(candidate, refusal.error, asked_at=asked_at)
            raise refusal
        self._count("refreshed")
        # The provider just issued material in this source's quota scopes:
        # any hold there ends (``TransferRepository.clear_quota_holds``).
        await self.repository.clear_quota_holds(self._quota_keys(candidate), answered_at=self.clock())
        return replace(candidate, endpoints=fresh.endpoints, expires_at=fresh.expires_at)

    @staticmethod
    def _refresh_preparing_answer(provider, result: ResolutionResult, *, continuing: bool = False) -> bool:
        """A refresh's legitimate provider-pending answer
        (``CandidateRefreshContinuation``): PREPARING, the resource it is
        prepared on, nothing else -- and, when it starts a preparation, the
        provider-stated positive, finite bound. Anything else keeps its
        existing meaning."""
        if not (isinstance(provider, CandidateRefreshContinuation) and isinstance(result, ResolutionResult)
                and result.state == ResourceState.PREPARING and result.observation is not None
                and result.observation.resource is not None and not result.candidates
                and result.error is None and result.input_required is None and result.discovery is None):
            return False
        if continuing:
            return True
        bound = result.preparation_deadline_seconds
        return (isinstance(bound, (int, float)) and not isinstance(bound, bool)
                and math.isfinite(float(bound)) and float(bound) > 0)

    async def _hold_issuance_preparation(self, artifact: Artifact, candidate: TransferCandidate,
                                         pending: ProviderIssuancePending) -> None:
        """A dispatch's issuance answered provider-pending: the artifact enters
        the same durable refresh preparation a recovery refresh does
        (``refresh_pending`` at core's cadence, deadline fixed now), so the
        refresh owner continues it -- the preparation is never started again
        and no failure is counted. Nothing is held while it lasts."""
        context = await self.repository.recovery_context(artifact.id)
        decision_key = (str(context.get("recovery_decision_id") or "")
                        or f"legacy:{artifact.id}:{int(context.get('recovery_epoch') or 0)}:refresh")
        now = self.clock()
        deadline = now + float(pending.result.preparation_deadline_seconds)
        retry_at = min(now + max(1.0, float(self.policy.resource_poll_interval)), deadline)
        held = await self.repository.hold_issuance_preparation(
            artifact.id, pending.record, candidate.provider_id, pending.result, deadline=deadline,
            decision_id=decision_key, candidate_id=str(candidate.id), retry_at=retry_at)
        self._count("refresh_preparing" if held else "stale")

    async def _own_artifact(self, record: RequestRecord) -> Artifact | None:
        """The one non-terminal artifact a request is materialized as (its
        origin request), or ``None`` -- none, or several (a decomposed root)."""
        own = [artifact for artifact in await self.repository.artifacts(record.transfer_id)
               if str(artifact.request_id) == str(record.id)
               and artifact.state not in {"completed", "cancelled", "deleted"}]
        return own[0] if len(own) == 1 else None

    def _preparation_retry_at(self, deadline: float) -> float:
        return min(self.clock() + max(1.0, float(self.policy.resource_poll_interval)), float(deadline))

    async def _hold_root_preparation(self, record: RequestRecord, attempt: ResolutionAttempt, provider,
                                     result: ResolutionResult) -> bool:
        """DP 1.0.18 L1: a request already materialized as its own artifact is
        resolved again -- operator Retry after its refresh failed, an operator
        route switch, an automatic route reselection -- and its provider
        answers provider-pending (a refresh-preparation fact). That answer is
        new material for the EXISTING artifact, never a resource of the
        request: binding it would fan its manifest out into a second artifact
        beside the materialized one. Provider-neutral: any continuation
        provider, any such request.

        - The artifact's SELECTED candidate is this provider's and no route
          replacement is owed (the same source re-issued): the answer is that
          artifact's refresh preparation (``hold_root_preparation``), continued
          by its refresh owner through ``refresh_prepared`` -- the generated
          material replaces that candidate in place.
        - Otherwise (the request's route moved to this provider): the answer
          is the request's own preparation (``hold_request_preparation``),
          continued at its resolution turns (``_continued_root_preparation``);
          the generated candidate then lands through the ordinary resolution
          path -- the in-place rebuild of the request's artifact, or the switch
          landing when one is owed -- exactly as an immediate answer would.

        ``False`` (not this case, or the hold was refused because the state
        moved) leaves the answer to the ordinary path."""
        artifact = await self._own_artifact(record)
        if artifact is None:
            return False
        now = self.clock()
        deadline = now + float(result.preparation_deadline_seconds)
        selected = (artifact.candidates[artifact.selected] if 0 <= artifact.selected < len(artifact.candidates)
                    else None)
        if (selected is not None and selected.provider_id == provider.descriptor.id
                and not await self.repository.route_replacement_pending(str(record.id))):
            context = await self.repository.recovery_context(artifact.id)
            decision_key = (str(context.get("recovery_decision_id") or "")
                            or f"legacy:{artifact.id}:{int(context.get('recovery_epoch') or 0)}:refresh")
            held = await self.repository.hold_root_preparation(
                attempt, artifact.id, result, deadline=deadline, decision_id=decision_key,
                candidate_id=str(selected.id), retry_at=self._preparation_retry_at(deadline))
        else:
            held = await self.repository.hold_request_preparation(
                attempt, result, deadline=deadline, retry_at=self._preparation_retry_at(deadline))
        self._count("refresh_preparing" if held else "stale")
        return held

    async def _continued_root_preparation(self, record: RequestRecord, provider) -> bool:
        """Before a root's provider is asked to resolve it (inside its
        resolution slot): ``True`` when an existing preparation decides this
        turn instead, so no second preparation is ever started.

        - The request's own preparation (``hold_request_preparation``) of
          this provider: past core's deadline it fails truthfully (the
          request's ordinary failure); before its next poll nothing happens;
          otherwise the provider reads it once (``refresh_prepared``, given the
          request's "no candidate yet" form) -- still preparing: it waits
          again under its original deadline; candidates: they are this
          route attempt's answer, applied by the ordinary resolution owner.
          A preparation of another provider (the route moved again) is
          abandoned and the turn proceeds as usual; one that a later route
          attempt superseded no longer answers for the request at all
          (``request_preparation``).
        - The request's own artifact already waits on (or has recorded) an
          in-time preparation of this provider: the request is settled
          ``resolved`` without a provider call -- that artifact's refresh
          owner continues the one preparation.

        Only a continuation provider prepares anything: for every other
        provider this is ``False`` at once, with no read at all."""
        if not isinstance(provider, CandidateRefreshContinuation):
            return False
        pending = await self.repository.request_preparation(str(record.id))
        if pending is not None:
            if (pending["provider_id"] != provider.descriptor.id or pending["resource"] is None
                    or not isinstance(provider, CandidateRefreshContinuation)):
                await self.repository.end_request_preparation(pending["attempt_id"])
                return False
            return await self._continue_request_preparation(record, provider, pending)
        artifact = await self._own_artifact(record)
        if artifact is None:
            return False
        prepared = await self.repository.refresh_preparation(artifact.id)
        if (prepared is not None and prepared["request_id"] == str(record.id)
                and prepared["provider_id"] == provider.descriptor.id and self.clock() < prepared["deadline"]):
            settled = await self.repository.settle_root_preparation(str(record.id))
            self._count("refresh_preparing" if settled else "stale")
            return True
        return False

    async def _continue_request_preparation(self, record: RequestRecord, provider, pending: dict) -> bool:
        attempt = ResolutionAttempt(pending["attempt_id"], record.id, provider.descriptor.id, "preparing")
        if self.clock() >= pending["deadline"]:
            error = NormalizedError(
                Domain.RESOLUTION, Category.RESOLUTION_TEMPORARILY_FAILED, Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.AFTER_RERESOLUTION, origin=Origin.CORE,
                integration_id=provider.descriptor.id,
                diagnostic="the provider did not finish preparing the replacement before its deadline",
            )
            await self.repository.end_request_preparation(pending["attempt_id"], error=error)
            await self._request_failure(record, error, attempts=record.attempts + 1)
            return True
        request = await self._with_context(record.transfer_id, record.resolvable, provider, record=record)
        # The "no candidate yet" form: the request itself, with no endpoints.
        described = TransferCandidate(str(record.resolvable.name or "download"), (), 0,
                                      provider_id=provider.descriptor.id, refresh_request=request)
        try:
            result = self._authoritative_provider_result(
                provider.descriptor.id, await provider.refresh_prepared(described, pending["resource"]),
                request_kind=record.resolvable.kind, lan_host=await self._consented_lan_host(record))
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=provider.descriptor.id, domain=Domain.PROVIDER, stage=Stage.CANDIDATE_PREPARATION)
            result = ResolutionResult(ResourceState.UNKNOWN, error=error)
        if self._refresh_preparing_answer(provider, result, continuing=True):
            await self.repository.hold_request_preparation(
                attempt, result, deadline=pending["deadline"], retry_at=self._preparation_retry_at(pending["deadline"]),
                renew=True)
            return True
        if result.error or not result.candidates:
            error = result.error or self._error(Category.NO_TRANSFER_CANDIDATE, Stage.CANDIDATE_PREPARATION,
                                                domain=Domain.RESOLUTION)
            await self.repository.end_request_preparation(pending["attempt_id"], error=error)
            await self._request_failure(record, error, attempts=record.attempts + 1)
            return True
        if not await self.repository.end_request_preparation(pending["attempt_id"], reopen=True):
            return True
        await self._apply_resolution(record, replace(attempt, state="started"), provider,
                                     replace(result, observation=None))
        return True

    def _quota_keys(self, candidate: TransferCandidate, scope: QuotaScope | None = None) -> tuple:
        """The quota-hold keys a source falls under (``provider_quota_holds``):
        its provider account's and, for a host source, that account's use of
        its host -- or only ``scope``'s. None for a provider that states no
        account identity: one integration is never assumed to be one account."""
        provider = self.registry.providers.get(candidate.provider_id)
        account = provider.account_identity() if isinstance(provider, AccountIdentitySource) else ""
        if not account:
            return ()
        keys = []
        if scope in (None, QuotaScope.ACCOUNT):
            keys.append((candidate.provider_id, account, QuotaScope.ACCOUNT.value, ""))
        source = candidate.source_identity
        if (scope in (None, QuotaScope.HOST) and source is not None and source.scope == "host"
                and str(source.key or "").strip()):
            keys.append((candidate.provider_id, account, QuotaScope.HOST.value, str(source.key).strip()))
        return tuple(keys)

    async def _record_quota_refusal(self, candidate: TransferCandidate, error: NormalizedError, *,
                                    asked_at: float) -> None:
        """A provider's refusal that states a quota scope holds that scope
        (renewing a current hold); any other refusal changes no hold."""
        scope = quota_scope(error)
        if scope is None or error.integration_id not in ("", candidate.provider_id):
            return
        for key in self._quota_keys(candidate, scope):
            await self.repository.hold_quota(key, asked_at=asked_at, now=self.clock(),
                                             requalify_seconds=self.policy.quota_requalify_seconds)

    def _count(self, name: str, amount: float = 1) -> None:
        """Add to the execution pass in progress' summary (nothing between passes)."""
        if self._pass_counts is not None:
            self._pass_counts[name] += amount

    def _record_admission(self, observed: ExecutionObservation) -> None:
        """This engine natively admitted ``observed``'s attempt: the executor
        answered its start with a job (live, or already terminal) -- not an
        uncertain acknowledgement and not a deferral that created nothing."""
        if observed.state in {ExecutionState.QUEUED, ExecutionState.RUNNING, ExecutionState.SUCCEEDED,
                              ExecutionState.FAILED, ExecutionState.ABSENT}:
            self._admitted_executions.add(observed.handle.attempt_id)
            self._count("starts")

    def _owned_disappearance(self, observed: ExecutionObservation | None) -> bool:
        """Whether an ABSENT observation is the disappearance of a
        current-generation attempt this engine admitted -- a failure of the
        selected execution path -- rather than a historical handle found
        missing by reconciliation after a restart."""
        return (observed is not None and observed.state == ExecutionState.ABSENT
                and observed.handle.attempt_id in self._admitted_executions)

    def _require_prepared(self, prepared, executor_id: str, attempt_id: str) -> None:
        if (not isinstance(prepared, ExecutionHandle) or prepared.executor_id != executor_id
                or prepared.attempt_id != attempt_id or not isinstance(prepared.correlation, Mapping)
                or not (prepared.native is None or isinstance(prepared.native, Mapping))):
            raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.QUEUE))

    async def _native_retry_available(self, executor, previous: ExecutionHandle) -> bool:
        """Static capability AND current runtime availability, for a previous
        attempt of this very executor."""
        if not executor.capabilities.native_assisted_retry or previous.executor_id != executor.descriptor.id:
            return False
        try:
            health = await executor.health()
        except Exception:
            return False
        return ExecutorRuntimeCapability.NATIVE_ASSISTED_RETRY in health.available_runtime_capabilities

    async def _continue_executor_input(self, challenge: InputChallenge, artifacts):
        if not await self.inputs.has(challenge) or not await self._live(challenge.transfer_id, admission=True):
            return
        artifact = next((item for item in artifacts if item.id == challenge.artifact_id), None)
        if artifact is None or artifact.state != "input_required" or not artifact.candidates:
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
            return
        # Universal execution-admission invariant (DP 1.0.12 canonical
        # architecture correction, Workstream A): an interactive executor-
        # input continuation (``start_with_input``/``prepare_with_input`` +
        # ``start``, below) is a native side effect exactly like
        # ``executor.prepare()`` in ``_dispatch()`` -- it must stop for the
        # SAME HOLD/STALE authority before either native call, not only the
        # ordinary dispatch path.
        admission = await self.repository.materialization_authorization(artifact)
        if admission.kind == MaterializationAdmissionKind.HOLD:
            return
        if admission.kind == MaterializationAdmissionKind.STALE:
            await self.challenges.clear(challenge)
            await self.inputs.clear(challenge.id)
            await self._retire_stale_materialization(artifact)
            return
        candidate = artifact.candidates[artifact.selected]
        try:
            executor = self.registry.executor_for_subject(ExecutionSubject.of(candidate))
        except TransferError:
            executor = None
        if (executor is None or executor.descriptor.id != challenge.integration_id
                or not executor.capabilities.transient_input):
            # The challenged executor is no longer the selected claimant: its
            # challenge is retired, the submitted input dies unused, and the
            # artifact re-enters ordinary routing (which asks again through the
            # one INPUT_REQUIRED lifecycle if the new claimant needs input).
            await self._retire_executor_challenge(challenge, artifact)
            return
        # The challenge's operation IS this continuation's attempt, so the work
        # names it explicitly rather than inheriting the artifact's current one.
        work = self._work(artifact, candidate, challenge.operation_id)
        submitted = None

        if artifact.execution is not None and artifact.execution.attempt_id == challenge.operation_id:
            try:
                # The same writer continues: exactly the plan it was admitted under.
                request = ExecutionRequest(work, challenge.operation_id,
                                           continuation=await self.repository.execution_continuation(
                                               challenge.operation_id),
                                           context=await self._request_context(challenge.transfer_id))
                async with self._dispatch_lock:
                    if not self.dispatch_permitted or not await self._live(challenge.transfer_id, admission=True):
                        return
                    # Close the TOCTOU window (specification section 7.4):
                    # revalidate the same authority immediately before the
                    # irreversible native commitment below.
                    revalidation = await self.repository.materialization_authorization(artifact)
                    if revalidation.kind != MaterializationAdmissionKind.PROCEED:
                        return
                    occupied = await self.repository.occupied_execution_slots(
                        self.clock(), exclude_artifact_id=artifact.id,
                    )
                    if occupied >= max(1, self.policy.max_active_executions) or not await self.runtime.admit(executor):
                        return
                    submitted = await self._take_input(challenge, artifact.request_id, self._input_scope(candidate),
                                                        self._input_address(candidate))
                    if submitted is None:
                        return
                    await self.inputs.mark_use(artifact.transfer_id, artifact.request_id, str(candidate.id),
                                               submitted.token)
                    observed = await self._start_converged(
                        executor, request, artifact.execution,
                        lambda ready: executor.start_with_input(ready, artifact.execution, submitted))
                    self._record_admission(observed)
                    current = next(item for item in await self.repository.artifacts(challenge.transfer_id) if item.id == artifact.id)
                    await self._execution_result(current, executor, observed)
                    await self.challenges.current(challenge.transfer_id)
            except Exception as exc:
                secrets = submitted.secret_values() if submitted else ()
                error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                    exc, integration_id=challenge.integration_id, domain=Domain.EXECUTOR, stage=Stage.QUEUE, secrets=secrets)
                await self.challenges.clear(challenge)
                await self.repository.artifact_state(artifact.id, "error", error=error)
                await self.repository.outcome(challenge.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
            finally:
                if submitted:
                    submitted.discard()
            return

        try:
            footprint = self._footprint(executor, work)
            # A new writer after input: planned by the one planner, like any admission.
            _state, _facts, plan = await self._plan_material(artifact, candidate, executor, work, "admission")
            request = ExecutionRequest(work, challenge.operation_id, continuation=plan,
                                       context=await self._request_context(challenge.transfer_id))
            async with self._dispatch_lock:
                if not self.dispatch_permitted or not await self._live(challenge.transfer_id, admission=True):
                    return
                # Close the TOCTOU window (specification section 7.4):
                # revalidate the same authority immediately before the
                # irreversible native commitment below.
                revalidation = await self.repository.materialization_authorization(artifact)
                if revalidation.kind != MaterializationAdmissionKind.PROCEED:
                    return
                occupied = await self.repository.occupied_execution_slots(
                    self.clock(), exclude_artifact_id=artifact.id,
                )
                if occupied >= max(1, self.policy.max_active_executions) or not await self.runtime.admit(executor):
                    return
                submitted = await self._take_input(challenge, artifact.request_id, self._input_scope(candidate),
                                                        self._input_address(candidate))
                if submitted is None:
                    return
                await self.inputs.mark_use(artifact.transfer_id, artifact.request_id, str(candidate.id),
                                           submitted.token)
                prepared = executor.prepare_with_input(request, submitted)
                if isinstance(prepared, InputRequirement):
                    await self.challenges.replace(challenge, prepared)
                    return
                self._require_prepared(prepared, challenge.integration_id, challenge.operation_id)
                if not await self.repository.prepare_execution(
                        artifact, prepared, from_input_required=True,
                        target_initially_absent=material_initially_absent(work.materialization, footprint),
                        continuation=plan):
                    return
                handle = prepared
            await self.challenges.clear(challenge)
            try:
                observed = await self._start_converged(executor, request, handle, lambda ready: executor.start(ready, handle))
            except Exception as exc:
                observed = ExecutionObservation(handle, ExecutionState.UNKNOWN,
                    error=unknown_failure(exc, integration_id=executor.descriptor.id, domain=Domain.EXECUTOR,
                                          stage=Stage.QUEUE, secrets=submitted.secret_values()))
            self._record_admission(observed)
            current = next(item for item in await self.repository.artifacts(challenge.transfer_id) if item.id == artifact.id)
            await self._execution_result(current, executor, observed)
        except Exception as exc:
            secrets = submitted.secret_values() if submitted else ()
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=challenge.integration_id, domain=Domain.EXECUTOR, stage=Stage.QUEUE, secrets=secrets)
            await self.challenges.clear(challenge)
            await self.repository.artifact_state(artifact.id, "error", error=error)
            await self.repository.outcome(challenge.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
        finally:
            if submitted:
                submitted.discard()

    async def _executor_input_required(self, artifact: Artifact, executor, candidate: TransferCandidate,
                                       observed: ExecutionObservation, requirement: InputRequirement) -> None:
        """An execution's ordinary requirement, matched by the one
        authentication-input owner before anyone is asked.

        Material the attempt was started with is rejected first (never offered
        again). Material the lineage holds for this target scope starts the
        next attempt of this same candidate through the existing handoff. A
        transfer asks one question at a time: a sibling needing the same
        answer is held unasked and released when it settles. A server identity
        that differs from the one confirmed in this lineage fails closed and is
        never re-presented."""
        used = await self.inputs.release_use(artifact.transfer_id, artifact.request_id, str(candidate.id))
        if used is not None:
            used_scope = await self.inputs.token_scope(used)
            if used_scope is not None and used_scope != self._requirement_scope(requirement, self._input_scope(candidate)):
                # The question is another authority's: the material the
                # attempt used was for its own and is not refuted by it.
                await self.inputs.release(used)
            else:
                await self._settle_input(artifact.transfer_id, used, accepted=False)
        resolution = await self._match_input(artifact.transfer_id, artifact.request_id, self._input_scope(candidate),
                                             requirement)
        if resolution.outcome == AuthOutcome.SATISFIED:
            await self.inputs.hand_off(artifact.transfer_id, artifact.request_id, str(candidate.id),
                                       executor.descriptor.id, resolution.submitted)
            await self.repository.artifact_state(artifact.id, "queued", release=True)
            return
        if resolution.outcome == AuthOutcome.IDENTITY_CHANGED:
            error = self._error(Category.HOST_KEY_FAILURE, Stage.EXECUTION, domain=Domain.SECURITY,
                                retryability=Retryability.NEVER)
            await self.repository.artifact_state(artifact.id, "error", error=error)
            await self.repository.outcome(artifact.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
            return
        current = await self.challenges.current(artifact.transfer_id)
        if resolution.outcome == AuthOutcome.PENDING or (current is not None and current.artifact_id != artifact.id):
            await self.repository.artifact_state(artifact.id, "input_required")
            return
        await self.challenges.wait_executor(artifact, executor.descriptor.id, observed.handle.attempt_id,
                                            resolution.requirement)

    async def _retire_executor_challenge(self, challenge: InputChallenge, artifact: Artifact) -> None:
        """Retire an executor-origin challenge whose executor stopped being the
        selected claimant, and return the artifact to ordinary routing without
        orphaning a native writer: a challenged attempt is requeued only once
        its native work is positively stopped (or never existed)."""
        await self.challenges.clear(challenge)
        await self.inputs.clear(challenge.id)
        if artifact.execution is not None:
            owner = self.registry.executor_for_handle(artifact.execution)
            if owner is None:
                return
            observed = await self._observe_execution(owner, artifact.execution)
            await self.repository.execution(observed)
            if not observed.stopped:
                return
        await self.repository.artifact_state(artifact.id, "queued", release=True)

    async def _execution_result(self, artifact, executor, observed, *, defer_verification=False,
                                expected_writes=None):
        """``expected_writes`` is the attempt's durable write count read
        before ``observed`` was obtained (``TransferRepository.execution_writes``).
        An observation that something newer has superseded durably meanwhile
        -- the fast observation, a control -- is never written back: the
        attempt is observed afresh and decided on that instead."""
        observed = await self._accept_observation(artifact.execution, observed)
        artifact = replace(artifact, execution=observed.handle)
        idle_seconds = await self.repository.execution_idle_seconds(observed, self.clock())
        if await self.repository.execution(observed, expected_writes=expected_writes) is None:
            expected_writes = self.repository.execution_writes(observed.handle.attempt_id)
            observed = await self._accept_observation(artifact.execution,
                                                      await self._observe_execution(executor, artifact.execution))
            artifact = replace(artifact, execution=observed.handle)
            if await self.repository.execution(observed, expected_writes=expected_writes) is None:
                return                                   # superseded again: the next cycle decides
        if observed.resumable and observed.reports_material and self._material_checkpoint_due(
                observed.handle.attempt_id):
            await self._checkpoint_material(artifact, observed)
        elif observed.state == ExecutionState.FAILED and observed.reports_material:
            # The writer stopped by itself: what it reported written before it
            # stopped is checkpointed once, at this recovery handoff.
            await self._checkpoint_material(artifact, observed, forced="writer_failed")
        if artifact.candidates and executor.capabilities.transient_input:
            candidate = artifact.candidates[artifact.selected]
            requirement = executor.input_requirement(candidate, observed)
            if requirement is not None:
                if not isinstance(requirement, InputRequirement):
                    raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.RECONCILIATION))
                await self._executor_input_required(artifact, executor, candidate, observed, requirement)
                return
            if observed.state == ExecutionState.SUCCEEDED or observed.progress.completed_bytes > 0:
                # Bytes arrived: the material this attempt was started with is proven.
                token = await self.inputs.release_use(artifact.transfer_id, artifact.request_id, str(candidate.id))
                if token is not None:
                    await self._settle_input(artifact.transfer_id, token, accepted=True,
                                             proof=AccessProof(str(candidate.id), str(artifact.request_id)))
        if not await self._live(artifact.transfer_id):
            await self.repository.execution(await self._cancel_execution(executor, observed.handle))
            return
        transfer = await self.repository.get(artifact.transfer_id)
        if (observed.state in {ExecutionState.QUEUED, ExecutionState.RUNNING}
                and (transfer.paused or await self.repository.globally_paused())):
            await self._converge_execution(artifact, executor, observed)
            return
        if observed.state == ExecutionState.UNKNOWN:
            return
        if (observed.state == ExecutionState.RUNNING and observed.error is None and observed.activity.progress_expected
                and self.policy.stalled_after_seconds > 0 and idle_seconds >= self.policy.stalled_after_seconds):
            confirmed = await self._cancel_execution(executor, observed.handle)
            await self.repository.execution(confirmed)
            await self.repository.outcome(artifact.transfer_id, self._cancellation_outcome(
                confirmed, CancellationInitiator.POLICY), attempt_id=observed.handle.attempt_id)
            if confirmed.error or confirmed.state not in {ExecutionState.ABSENT, ExecutionState.CANCELLED}:
                return
            error = self._error(Category.TRANSFER_STALLED, Stage.EXECUTION, domain=Domain.EXECUTOR,
                retryability=Retryability.BACKOFF)
            await self._recover_artifact(artifact, error)
        elif observed.state == ExecutionState.SUCCEEDED:
            # Its success is durable (the artifact is ``verifying``). The
            # reconcile cycle's plain observation defers the stability-delayed
            # verification until it has released its lock (``_verify_pending``);
            # every other caller decides on its outcome now, so it waits.
            if defer_verification:
                self._pending_verifications[observed.handle.attempt_id] = (artifact, executor, observed)
            else:
                await self._verification(artifact, executor, observed)
            return
        elif observed.state == ExecutionState.FAILED:
            error = observed.error or self._error(Category.UNMAPPED_EXECUTOR_ERROR, Stage.EXECUTION, domain=Domain.EXECUTOR)
            await self._recover_artifact(artifact, error)
        elif observed.state == ExecutionState.ABSENT:
            error = self._error(Category.ORPHANED_RESOURCE, Stage.RECONCILIATION, domain=Domain.RECONCILIATION,
                                retryability=Retryability.BACKOFF)
            await self._recover_artifact(artifact, error)
        elif observed.state == ExecutionState.CANCELLED:
            await self.repository.outcome(artifact.transfer_id, TransferOutcome(OutcomeKind.CANCELLED,
                cancellation_initiator=CancellationInitiator.EXECUTOR), attempt_id=observed.handle.attempt_id)
        if observed.state in {ExecutionState.SUCCEEDED, ExecutionState.FAILED, ExecutionState.ABSENT,
                              ExecutionState.CANCELLED}:
            # Its terminal truth was acted on: nothing asks about it any more.
            self._admitted_executions.discard(observed.handle.attempt_id)


    async def _verify_succeeded(self, artifact, executor, observed):
        """THE completion verification of a succeeded execution (formerly
        inline in ``_execution_result``), run outside the reconcile cycle's
        lock: the existing verifier, including its stability delay, then the
        existing commit -- only while that same execution is still the
        artifact's current, verifying writer (another owner may have retired,
        replaced or cancelled it meanwhile, and then it decides)."""
        try:
            candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
            if candidate is None:
                raise TransferError(self._error(Category.NO_TRANSFER_CANDIDATE, Stage.VERIFICATION))
            work = self._work(artifact, candidate)
            footprint = self._footprint(executor, work)
            # DP 1.0.12 canonical lifecycle/recovery/completion rework,
            # Section 5: the executor's materialization report is a fact to
            # verify, never to trust. The one generalized verifier reconciles
            # the provider-reported size, the executor's final total and the
            # artifact's recorded size against stable local material (a size
            # that is unknown everywhere never collapses into an affirmative
            # zero-byte completion) and returns the size the material proves;
            # a missing/invalid report verifies nothing.
            verified = await verify_materialization(
                self.root, work.materialization, observed.materialization, footprint,
                reported_bytes=candidate.expected_bytes, observed_total=observed.progress.total_bytes,
                recorded_bytes=artifact.expected_bytes, integrity=candidate.integrity,
                delay=self.policy.adoption_stability_seconds,
            )

            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if (current is None or current.execution is None
                    or current.execution.attempt_id != observed.handle.attempt_id
                    or current.state != "verifying" or not await self._live(artifact.transfer_id)):
                return
            artifact = replace(current, execution=observed.handle)
            if verified is not None and await self.repository.record_materialization(observed.handle, verified.result):
                if work.materialization.kind == MaterializationKind.FILE and verified.total_bytes > 0:
                    # Normal completion is a forced checkpoint of the whole
                    # verified payload by the writer that produced it.
                    await self._checkpoint_material(artifact, observed, forced="completion",
                                                    ranges=((0, verified.total_bytes),))
                elif work.materialization.kind == MaterializationKind.COLLECTION:
                    # ...and of every verified member of a collection.
                    await self._checkpoint_material(artifact, observed, forced="completion", ranges=tuple(
                        (entry.relative_path, ((0, int(entry.bytes)),))
                        for entry in verified.result.entries if entry.bytes))
                # FUNC-001: record the canonical size fact durably alongside the
                # accepted size, so a restart reconstructs the same semantics
                # instead of re-reading a bare number. KNOWN_ZERO is returned
                # only when trusted affirmative-zero evidence AND stable
                # material proved it; an unknown/defaulted zero verifies nothing.
                await self.repository.artifact_state(
                    artifact.id, "completed", expected_bytes=verified.total_bytes,
                    size_knowledge=verified.size_knowledge,
                )
            else:
                error = self._error(Category.MATERIALIZATION_FAILED, Stage.VERIFICATION, domain=Domain.INTEGRITY,
                                    retryability=Retryability.AFTER_RESOURCE_CHANGE)
                # Read before the failure is recorded: ownership belongs to the
                # still-current execution, and is a durable admission-time fact
                # -- never inferred here from size, name, mtime or the executor.
                owned = await self.repository.execution_owns_target(observed.handle)
                # The payload failed verification: nothing in it keeps meaning.
                await self.repository.invalidate_material(artifact.id, "verification_rejected")
                # The rejection is a fact of this attempt. What it means -- an
                # existing alternate, or with none left a terminal failure -- is
                # the recovery owner's decision, reached through the same hook
                # a failed execution uses (which also records the failure
                # outcome once); it reads this recorded rejection rather than
                # verifying the attempt again.
                await self.repository.artifact_state(artifact.id, "error", error=error)
                if owned:
                    await self._retire_execution_owned_material(artifact, work, footprint)
                await self._recover_artifact(artifact, error)
            self._admitted_executions.discard(observed.handle.attempt_id)
        except Exception as exc:
            # The same authority as the commit: a verification that went stale
            # while it waited publishes nothing against its successor.
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if (current is None or current.execution is None
                    or current.execution.attempt_id != observed.handle.attempt_id
                    or current.state != "verifying" or not await self._live(artifact.transfer_id)):
                return
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc,
                integration_id=executor.descriptor.id, domain=Domain.RECONCILIATION, stage=Stage.VERIFICATION)
            await self.repository.artifact_state(artifact.id, "error", error=error)
            await self.repository.outcome(artifact.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))

    async def _verify_pending(self):
        """Verify every succeeded execution queued by ``_execution_result``,
        concurrently, and wait for them: one tracked task per attempt (a
        second drainer awaits the same task, never verifies twice), then one
        aggregation per affected transfer. Never under ``_execution_cycle_lock``:
        the stability interval is a verification requirement, not scheduler
        occupancy. The durable ``verifying`` state re-queues anything a
        restart interrupted on the next cycle."""
        transfers = set()
        for attempt, item in list(self._pending_verifications.items()):
            del self._pending_verifications[attempt]
            transfers.add(item[0].transfer_id)
            self._verification_task(*item)
        running = list(self._verifications.values())
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        for transfer_id in sorted(transfers):
            await self._aggregate(transfer_id)

    def _verification_task(self, artifact, executor, observed):
        """The one tracked verification of an attempt: created once, joined
        by every later caller until it finishes."""
        attempt = observed.handle.attempt_id
        task = self._verifications.get(attempt)
        if task is None:
            task = asyncio.ensure_future(self._verify_succeeded(artifact, executor, observed))
            self._verifications[attempt] = task
            task.add_done_callback(lambda _done, key=attempt: self._verifications.pop(key, None))
        return task

    async def _verification(self, artifact, executor, observed):
        """Verify one succeeded attempt now (joining a verification already
        under way), for a caller that decides on its outcome."""
        self._pending_verifications.pop(observed.handle.attempt_id, None)
        await self._verification_task(artifact, executor, observed)

    @staticmethod
    def _verification_rejected(artifact: Artifact, attempt_id: str) -> bool:
        """Whether attempt ``attempt_id``'s successful material was already
        judged and rejected by the canonical verifier (``_execution_result``):
        its success produced nothing that keeps meaning, so it is read as that
        recorded fact -- never verified again, never kept as a completed writer."""
        error = artifact.error
        return (artifact.state == "error" and error is not None and error.domain == Domain.INTEGRITY
                and error.stage == Stage.VERIFICATION and artifact.execution is not None
                and artifact.execution.attempt_id == attempt_id)

    async def _retire_execution_owned_material(self, artifact, work: ExecutionWork, footprint: ExecutionFootprint,
                                               *, prune_empty_parents=False, required=False) -> None:
        """Retire the material an execution itself created -- its FILE target
        or its dedicated COLLECTION root, plus its declared transient paths --
        through the one hardened cleanup owner. The caller has already proven
        positive execution ownership; this method never infers it.

        ``required`` says whether retirement is part of an obligation the
        caller still owes. Verification rejection does not owe one: that
        failure is already durable and a cleanup failure changes nothing about
        it, so it is logged. A deleted transfer's cleanup does owe one -- the
        space is not reclaimed until the material is gone -- so its failure
        propagates and the caller keeps the obligation open."""
        try:
            await asyncio.to_thread(retire_materialization, self.root, work.materialization, footprint,
                                    owned=True, prune_empty_parents=prune_empty_parents)
        except (TransferError, OSError) as exc:
            if required:
                raise
            logger.warning(
                "execution-owned invalid material could not be retired transfer=%s artifact=%s: %s",
                artifact.transfer_id, artifact.id, type(exc).__name__,
            )

    async def _retire_stopped_execution_material(self, executor, attempt: ExecutionAttempt) -> None:
        """Reclaim the incomplete material a CANCELLED or DELETED transfer's
        now-stopped execution positively owns.

        Ordering is the invariant, not an optimization: the caller reaches here
        only once it has positively observed that the native writer stopped, so
        nothing can still be writing what is removed. Ownership is the durable
        admission-time fact and nothing else -- never a file's name, size, age,
        path shape, provider or executor -- so material that pre-dated the
        execution, or that a newer attempt now owns, is not this execution's to
        retire and survives untouched.

        Delivered payload is out of scope twice over: a verified artifact's
        attempt is no longer a live writer and is never handed to cleanup at
        all, and a completed artifact is skipped outright here. A cancelled
        transfer reclaims its partial files as a deleted one does (1.0.3,
        operator 2026-11-22: Cancel left the pre-allocated file and its control
        file behind): a cancelled transfer is final -- Retry never reopens it
        (``ConvergenceEngine.retry``) -- so nothing can continue from that
        material. Anything that cannot be reconstructed from durable
        attempt facts raises instead of guessing, which leaves the caller's
        cleanup obligation open for the existing retry cadence.
        """
        transfer = await self.repository.get(attempt.transfer_id)
        if transfer is None or transfer.state not in {TransferState.CANCELLED, TransferState.DELETED}:
            return
        if not await self.repository.execution_owns_target(attempt.handle):
            return
        artifact = await self._current_artifact(attempt.transfer_id, attempt.artifact_id)
        if artifact is not None and artifact.state == "completed":
            return
        if artifact is None or attempt.candidate is None:
            raise TransferError(self._error(Category.LOCAL_CLEANUP_FAILED, Stage.CLEANUP, domain=Domain.CLEANUP,
                                            retryability=Retryability.AFTER_RESOURCE_CHANGE))
        work = self._work(artifact, attempt.candidate, attempt.handle.attempt_id)
        await self._retire_execution_owned_material(artifact, work, self._footprint(executor, work),
                                                    prune_empty_parents=True, required=True)

    async def _aggregate(self, transfer_id: int):
        """DP 1.0.12 recovery leveling, Sections 21-22: the decision and the
        write are one atomic ``TransferRepository.aggregate_lifecycle`` call
        (transfers/_repository_base.py) rather than several independently
        timed reads followed by a separate write -- see that method's
        docstring for why this is required, not merely tidier. This engine
        method now only supplies the one in-memory (non-database) fact the
        repository cannot see for itself, and runs the completion sequence
        (executor I/O; cannot happen inside that same bounded transaction)
        using the EXACT artifact snapshot the decision was made from."""
        challenge = await self.challenges.current(transfer_id)
        outcome = await self.repository.aggregate_lifecycle(transfer_id, input_required=bool(challenge))
        transfer = await self.repository.get(transfer_id)
        if transfer is not None and transfer.state in TERMINAL_TRANSFER_STATES:
            # A terminal lineage has no legitimate consumer left -- except a
            # candidate another transfer's canonical artifact adopted, whose
            # proven access now lives as long as that owner.
            adopted = ({} if transfer.state in {TransferState.DELETED, TransferState.CANCELLED}
                       else await self.canonical.adopted_candidates(transfer_id))
            await self.inputs.discard_transfer(transfer_id, adopted=adopted)
            for request_id in [key for key, (owner, _carried) in self._evidence_carried.items()
                               if owner == transfer_id]:
                del self._evidence_carried[request_id]
        if outcome is None:
            return
        if outcome.should_complete:
            await self._complete(transfer_id, outcome.artifacts)

    async def _complete(self, transfer_id: int, artifacts):
        if (await self.repository.get(transfer_id)).state == TransferState.POST_PROCESSING:
            return
        outputs: list[str] = []
        for artifact in artifacts:
            executor = None
            try:
                executor, work, footprint = self._artifact_work(artifact)
                if executor is None or work is None:
                    raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.VERIFICATION,
                        domain=Domain.REQUEST, retryability=Retryability.NEVER))
            except TransferError as exc:
                await self.repository.artifact_state(artifact.id, "error", error=exc.error)
                await self.repository.state(transfer_id, TransferState.FAILED, error=exc.error)
                return
            try:
                # FUNC-001: empty material is acceptable only where canonical
                # durable size truth affirmatively says this object is zero
                # bytes. The presence of an execution is not evidence about
                # size -- every failed, pathological and unknown-size execution
                # has one too -- so it can never authorize committing an empty
                # file as delivered artifact material. This boundary defends
                # itself directly rather than relying on upstream sequencing:
                # reached with unproven material through any caller, it fails
                # closed into the requeue/verification path below.
                paths = await self._delivered_paths(artifact, work, footprint)
                if paths is not None:
                    outputs.extend(paths)
                    continue
                if artifact.execution:
                    stopped = await self._cancel_execution(executor, artifact.execution)
                    await self.repository.execution(stopped)
                    if not stopped.stopped:
                        raise TransferError(stopped.error or self._error(
                            Category.RECONCILIATION_FAILED, Stage.RECONCILIATION, retryability=Retryability.BACKOFF))
                await self.repository.artifact_state(artifact.id, "queued", release=True)
                await self.repository.state(transfer_id, TransferState.QUEUED)
                return
            except Exception as exc:
                error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc,
                    integration_id=executor.descriptor.id if executor else "", domain=Domain.EXECUTOR, stage=Stage.VERIFICATION)
                await self.repository.artifact_state(artifact.id, "error", error=error)
                await self.repository.state(transfer_id, TransferState.FAILED, error=error)
                await self.repository.outcome(transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
                return
        if self.postprocessors:
            await self.repository.state(transfer_id, TransferState.POST_PROCESSING, progress=100, verified=True)
            await self.repository.queue_postprocessing(transfer_id, self.postprocessors, tuple(outputs))
            return
        await self._delivered(transfer_id)

    async def _delivered_paths(self, artifact: Artifact, work: ExecutionWork, footprint: ExecutionFootprint):
        """THE delivery-time re-verification of an artifact's recorded
        material (``transfers.filesystem.verified_material_paths``): its final
        paths, or ``None`` when the material is gone or changed."""
        stored = (await self.repository.execution_materialization(artifact.execution.attempt_id)
                  if artifact.execution else None)
        return await asyncio.to_thread(
            verified_material_paths, self.root, work.materialization, stored, footprint,
            expected_bytes=artifact.expected_bytes,
            allow_empty=artifact.size_knowledge == SizeKnowledge.KNOWN_ZERO,
        )

    async def _material_present(self, artifact: Artifact) -> bool:
        """Whether a completed artifact's material is present and unchanged
        NOW, by the same re-verification delivery used. Anything that cannot
        be verified -- no executor for its handle, no selection, a refused
        plan, an unreadable path -- is not present."""
        return await self.delivered_material(artifact) is not None

    async def delivered_material(self, artifact: Artifact) -> tuple[str, ...] | None:
        """A completed artifact's delivered paths as verified NOW, by the same
        re-verification delivery used, or ``None`` when they cannot be
        verified. Read-only: the external delivery owner (``external``)
        commits nothing it did not see here."""
        try:
            executor, work, footprint = self._artifact_work(artifact)
            if executor is None or work is None:
                return None
            return await self._delivered_paths(artifact, work, footprint)
        except (TransferError, OSError, ValueError):
            return None

    async def _open_material(self, artifact: Artifact):
        """One descriptor on a completed FILE artifact's CURRENT local material,
        admitted under exactly the delivery-time re-verification gate
        (``filesystem.open_payload``: the artifact's own planned target beneath
        the download root, no native sidecar, no symlink, a regular file of its
        durable size): ``(descriptor, stat)``, or ``None``. The caller closes it.
        A collection artifact has no single payload and is ``None``."""
        if artifact.state != "completed" or artifact.size_knowledge != SizeKnowledge.KNOWN_POSITIVE:
            return None
        executor, work, footprint = self._artifact_work(artifact)
        if executor is None or work is None or work.materialization.kind != MaterializationKind.FILE:
            return None
        # Download storage only: the planned target and every native sidecar
        # must lie inside it, exactly as for any execution.
        validate_plan(self.root, work.materialization, footprint)
        return await asyncio.to_thread(
            open_payload, work.materialization.target, artifact.expected_bytes,
            (*footprint.transient_paths, *footprint.transient_trees))

    async def material_fingerprint(self, artifact: Artifact) -> LocalMaterial | None:
        """Neutral bounded content evidence of a completed FILE artifact's
        CURRENT local material, with the filesystem identity of the very file
        the windows were read from (``LocalMaterial``); ``None`` when that
        material cannot be verified now. Sampled through the injected
        ``material_sampler`` -- the one shared window/digest definition every
        transport sample uses (first and last window, never a whole-file hash)
        -- from one descriptor ``_open_material`` admitted, and trusted only if
        it is still the same file afterwards. Reads at most two windows; writes
        nothing; never contacts a provider or reads the artifact's old route."""
        if self.material_sampler is None:
            return None
        try:
            opened = await self._open_material(artifact)
            if opened is None:
                return None
            descriptor, before = opened
            try:
                sample = await self.material_sampler(
                    before.st_size,
                    lambda offset, count: asyncio.to_thread(read_payload, descriptor, offset, count))
                if not await asyncio.to_thread(payload_unchanged, descriptor, before):
                    return None
            finally:
                os.close(descriptor)
        except (TransferError, OSError, ValueError):
            return None
        fingerprint = ArtifactFingerprint(*sample)
        if fingerprint.kind == FingerprintKind.UNAVAILABLE:
            return None
        return LocalMaterial(fingerprint, payload_identity(before))

    async def _material_identity(self, artifact: Artifact) -> tuple | None:
        """The filesystem identity of a completed FILE artifact's current local
        material, admitted under the same gate as its sample (no read): what
        ``CanonicalOwnership.attach`` compares, inside its transaction, with
        the identity the final proof sampled -- a file removed or replaced
        since that proof is not the object that was proven."""
        try:
            opened = await self._open_material(artifact)
        except (TransferError, OSError, ValueError):
            return None
        if opened is None:
            return None
        descriptor, info = opened
        os.close(descriptor)
        return payload_identity(info)

    async def _delivered(self, transfer_id):
        if await self.repository.state(transfer_id, TransferState.COMPLETED, progress=100, verified=True):
            await self.repository.outcome(transfer_id, TransferOutcome(OutcomeKind.SUCCESS))
            if self.policy.cleanup_after_completion:
                await self._cleanup_resources(transfer_id)

    async def recover_postprocessing(self):
        for job in await self.repository.interrupted_postprocessing():
            error = self._error(Category.RECOVERY_FAILED, Stage.POST_PROCESSING, domain=Domain.POST_PROCESSING)
            outcome = TransferOutcome(OutcomeKind.FAILURE, error)
            await self.repository.outcome(job["transfer_id"], outcome)
            if await self.repository.finish_postprocessing(job["transfer_id"], job["processor_id"], outcome):
                await self._delivered(job["transfer_id"])

    async def process_postprocessors(self):
        async with self._postprocess_lock:
            processors = {item.descriptor.id: item for item in self.postprocessors}
            for job in await self.repository.postprocessing_jobs():
                transfer_id, processor_id = job["transfer_id"], job["processor_id"]
                if not await self._live(transfer_id, admission=True):
                    continue
                if not await self.repository.claim_postprocessing(transfer_id, processor_id):
                    continue
                processor = processors.get(processor_id)
                try:
                    if processor is None:
                        raise TransferError(self._error(Category.UNSUPPORTED_CAPABILITY, Stage.POST_PROCESSING, domain=Domain.POST_PROCESSING))
                    outcome = await processor.process(transfer_id, tuple(codec.load(job["paths"])))
                    if not isinstance(outcome, TransferOutcome):
                        raise TransferError(self._error(Category.INVALID_ADAPTER_RESPONSE, Stage.POST_PROCESSING, domain=Domain.POST_PROCESSING))
                except Exception as exc:
                    error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc,
                        integration_id=processor_id, domain=Domain.POST_PROCESSING, stage=Stage.POST_PROCESSING)
                    outcome = TransferOutcome(OutcomeKind.FAILURE, error)
                await self.repository.outcome(transfer_id, outcome)
                if await self.repository.finish_postprocessing(transfer_id, processor_id, outcome):
                    await self._delivered(transfer_id)

    async def select_artifact(self, transfer_id: int, artifact_id: int, *, selected: bool, expected_demand=None):
        transfer = await self.repository.get(transfer_id)
        if not transfer or transfer.state in {TransferState.DELETED, TransferState.CONSOLIDATED}:
            raise KeyError(transfer_id)
        changed = await self.repository.select_artifact(transfer_id, artifact_id, selected,
                                                        expected_demand=expected_demand)
        if changed and selected and transfer.state == TransferState.COMPLETED:
            # A file NEWLY selected on a completed transfer (selecting one that
            # already is selected changes nothing and reopens nothing) is a
            # new delivery: its
            # post-processing must run again over the whole delivered set, so
            # the reset commits with the reopening transition. Only live
            # post-processing refuses it while the transfer stays COMPLETED;
            # one that already left COMPLETED (another owner reopened,
            # deleted or consolidated it) is governed by that owner.
            if not await self.repository.state(transfer_id, TransferState.QUEUED, operator=True,
                                               expected_epoch=transfer.epoch, reset_postprocessing=True):
                current = await self.repository.get(transfer_id)
                if current is not None and current.state == TransferState.COMPLETED:
                    raise TransferError(NormalizedError(Domain.LIFECYCLE, Category.RESOURCE_STATE_CONFLICT, Stage.QUEUE))

    async def cancel_artifact(self, transfer_id: int, artifact_id: int):
        artifact = next((item for item in await self.repository.artifacts(transfer_id) if item.id == artifact_id), None)
        if artifact is None:
            raise KeyError(artifact_id)
        if artifact.execution:
            executor = self.registry.executor_for_handle(artifact.execution)
            stopped = await self._cancel_execution(executor, artifact.execution)
            await self.repository.execution(stopped)
            await self.repository.outcome(transfer_id, self._cancellation_outcome(stopped),
                                          attempt_id=artifact.execution.attempt_id)
            if not stopped.stopped:
                # Acknowledgement is not stop truth: the attempt stays owned
                # and reconciled until its native writer is proven stopped.
                raise TransferError(stopped.error or self._error(
                    Category.RECONCILIATION_FAILED, Stage.CLEANUP, domain=Domain.RECONCILIATION,
                    retryability=Retryability.BACKOFF))
        # The operator's withdrawal of the artifact (``aggregate_lifecycle``).
        await self.repository.artifact_state(artifact_id, "cancelled", withdrawn=True)
        await self._aggregate(transfer_id)

    async def submit_input(self, transfer_id: int, challenge_id: str, method: str, values, *,
                           generation: int | None = None, expected_demand=None, binding: str | None = None,
                           require_recipient: bool = False):
        """``generation``: the challenge generation the answer was given for, when the
        caller knows it (a browser's answer). ``expected_demand``: the outstanding
        demand the answer was authorized against (a browser answers only while its
        own request is the transfer's one demand); ``None`` is the application's own
        unconditional answer. The broker receives a fenced answer only while that
        demand is exactly the transfer's outstanding demand (``under_sole_demand``),
        and retains it with the answer: its consumer verifies it again (``_take_input``).

        ``binding``: the presentation the answer was given for (``challenge_binding``:
        id, generation, recipient, methods, server identity); when given, it must still
        be the question's current one. ``require_recipient``: credentials are accepted
        only for a question whose recipient can be established (AUDIT-1.0.16 R2-1);
        confirming a server's identity carries none and needs no recipient. The
        application's input command -- the one way a person's answer reaches the
        engine, from the app and from a browser -- always requires it."""
        transfer = await self.repository.get(transfer_id)
        if transfer is None:
            raise KeyError(transfer_id)
        challenge = await self.challenges.current(transfer_id)
        if transfer.state != TransferState.INPUT_REQUIRED or challenge is None or challenge.id != challenge_id \
                or (generation is not None and challenge.generation != generation):
            raise InputSubmissionRejected("Input challenge is stale")
        if challenge.origin == InputOrigin.EVIDENCE and await self._evidence_target(challenge) is None:
            await self.challenges.clear(challenge)
            raise InputSubmissionRejected("Input challenge is stale")
        recipient = None
        if binding is not None or (require_recipient and credential_bearing(method)):
            recipient = await challenge_recipient(self.repository, challenge)
            if require_recipient and credential_bearing(method) and not recipient:
                raise InputRecipientUnknown("No recipient can be established for this question")
            if binding is not None and binding != challenge_binding(challenge, recipient):
                raise InputChallengeChanged("Input challenge changed")
        if expected_demand is None:
            await self.inputs.submit(challenge, method, values, recipient=recipient)
        else:
            authority = frozenset(str(item) for item in expected_demand)
            held, _ = await self.repository.under_sole_demand(
                transfer_id, authority,
                lambda: self.inputs.submit(challenge, method, values, authority=authority, recipient=recipient))
            if not held:
                raise InputSubmissionRejected("The transfer's requests changed")
        # An answer is resolution work now: a running cycle serves it at its
        # next admission boundary, never after the whole cycle.
        self._resolution_opportunity(transfer_id)
        return challenge

    # ── Authentication Input Context: the engine is the owner's one consumer ──

    async def _lineage(self, transfer_id: int, request_id) -> tuple[str, ...]:
        """``request_id`` first, then each ancestor; the lineage root last."""
        records = {item.id: item for item in await self.repository.requests(transfer_id)}
        chain, current = [], records.get(str(request_id))
        while current is not None and current.id not in chain:
            chain.append(current.id)
            current = records.get(current.parent_id) if current.parent_id else None
        return tuple(chain) or (str(request_id),)

    @staticmethod
    def _input_address(candidate):
        """The address a candidate's consumer delivers an answer to: its first endpoint."""
        return candidate.endpoints[0].address if candidate is not None and candidate.endpoints else ""

    @staticmethod
    def _input_scope(candidate):
        return auth_scope(candidate.endpoints[0].address) if candidate is not None and candidate.endpoints else None

    async def _admit_supplied(self, transfer_id: int, request_id: str, address, values) -> None:
        scope = auth_scope(address)
        if await self.inputs.supply(transfer_id, request_id, scope, values, origin="admission"):
            await self.challenges.record(transfer_id, "auth_supplied", scope.family)

    @staticmethod
    def _requirement_scope(requirement, scope):
        """THE authentication target of a requirement: the authority that
        asked when it is not the subject's own (``InputRequirement.authority``,
        e.g. a server the address moved to), else the subject's ``scope``.
        Every match, question and answer is keyed by exactly this, so an
        answer is only ever offered back to the authority it was given for."""
        authority = getattr(requirement, "authority", "") if requirement is not None else ""
        return auth_scope(authority) if authority else scope

    async def _match_input(self, transfer_id: int, request_id, scope, requirement):
        return await self.inputs.resolve(transfer_id, await self._lineage(transfer_id, request_id),
                                         self._requirement_scope(requirement, scope), requirement)

    async def _concluded_input(self, transfer_id: int, submitted, requirement, scope) -> None:
        """What a further requirement says about material a consumer used:
        a refusal only when the requirement is for that material's own
        authority. A question from ANOTHER authority (a server the address
        moved to) proves nothing against it, so its lease ends without a
        verdict."""
        if submitted is None or submitted.token is None:
            return
        if submitted.scope is not None and submitted.scope != self._requirement_scope(requirement, scope):
            await self.inputs.release(submitted.token)
            return
        await self._settle_input(transfer_id, submitted.token, accepted=False)

    async def _settle_input(self, transfer_id: int, token, *, accepted: bool, proof: AccessProof | None = None):
        transition = await self.inputs.settle(token, accepted=accepted, proof=proof)
        if transition is not None:
            await self.challenges.record(transfer_id, transition[0], transition[1])
            if accepted:
                await self._release_input_holds(transfer_id)
        return transition

    async def _adopted_input(self, artifact: Artifact, candidate: TransferCandidate):
        origin = await self.canonical.origin_for(artifact, candidate)
        if origin is None:
            return None
        submitted = await self.inputs.adopted_input(
            artifact.transfer_id, artifact.request_id, str(candidate.id), self._input_scope(candidate),
            candidate.accepted_input_methods, origin=(origin.contributing_transfer_id, origin.request.id))
        if submitted is not None:
            scope = self._input_scope(candidate)
            await self.challenges.record(artifact.transfer_id, "proven_access_used", scope.family if scope else "")
        return submitted

    async def _take_input(self, challenge: InputChallenge, request_id, scope, address):
        """THE consumption of an answer, for every continuation (provider, evidence,
        executor). An answer given under a retained demand authority (a browser's,
        1.0.16 WS2) is taken only while that authority is still exactly the
        transfer's outstanding demand, checked and taken inside one write
        transaction (``under_sole_demand``), so no demand admitted or withdrawn
        meanwhile can slip between them. One that no longer holds is destroyed
        unused (``discard``) -- never lineage material, confirmed identity, leased
        input or proven access -- and the challenge stays current, to be answered
        again by whoever may now.

        ``address``: the address this consumer is about to use (the request's
        payload, or the candidate's first endpoint). The answer is delivered only
        to the recipient it was accepted for (``challenge_recipient`` at
        ``submit_input``); one accepted for another is destroyed unused in the
        same take (AUDIT-1.0.16 R2-2), the question staying current."""
        scope = self._requirement_scope(challenge, scope)
        recipient = safe_route_endpoint(challenge.authority or (address if isinstance(address, str) else ""))[0] or ""
        chain = await self._lineage(challenge.transfer_id, request_id)
        pending, authority = await self.inputs.authority(challenge)
        if not pending:
            return None
        if authority is None:
            submitted = await self.inputs.take(challenge, chain=chain, scope=scope, recipient=recipient)
        else:
            held, submitted = await self.repository.under_sole_demand(
                challenge.transfer_id, authority,
                lambda: self.inputs.take(challenge, chain=chain, scope=scope, authority=authority,
                                         recipient=recipient))
            if not held:
                await self.inputs.discard(challenge.id, authority=authority)
                return None
        if submitted is not None and scope is not None and challenge.reason == InputReason.SERVER_IDENTITY_REQUIRED:
            await self.challenges.record(challenge.transfer_id, "server_identity_confirmed", scope.family)
        return submitted

    async def _release_input_holds(self, transfer_id: int) -> None:
        """Siblings held unasked while one lineage answer was being settled
        return to ordinary dispatch; each then matches that answer itself."""
        current = await self.challenges.current(transfer_id)
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.state == "input_required" and (current is None or current.artifact_id != artifact.id):
                await self.repository.artifact_state(artifact.id, "queued", release=True)

    async def withdraw_demand(self, demand_ids, *, by: str) -> list[int]:
        """Withdraw submitter demand and let the existing lifecycle decide
        what that means: a transfer whose work no outstanding demand still
        needs is cancelled (``settle_withdrawn_demand``); one that still
        serves anyone else's demand continues untouched."""
        await self.repository.withdraw_demand(demand_ids, by=by)
        return await self.settle_withdrawn_demand()

    async def settle_withdrawn_demand(self) -> list[int]:
        """Cancel, through the canonical ``cancel``, every live transfer that
        had demand and now serves none (``repository.unwanted_transfers``).
        Derived from durable demand alone and run at the start of every
        resolution cycle, so a withdrawal interrupted before this ran -- an
        account disable, a crash -- is completed by the next cycle. A transfer
        whose cancellation fails is reported and found again next cycle."""
        settled = []
        for transfer_id in await self.repository.unwanted_transfers():
            try:
                # Authorized against "no outstanding demand": a demand that
                # arrived since ``unwanted_transfers`` read keeps the work.
                await self.cancel(transfer_id, expected_demand=frozenset())
            except Exception as exc:  # noqa: BLE001 - one transfer never stops the others
                logger.warning("Withdrawn demand could not settle transfer %s yet: %s",
                               transfer_id, type(exc).__name__)
                continue
            settled.append(transfer_id)
        return settled

    async def cancel(self, transfer_id: int, *, expected_demand=None):
        """``expected_demand``: the outstanding demand the cancel was
        authorized against; checked in the cancel's own transaction
        (``repository.hold_demand``), so later demand is never cancelled."""
        lock = self._transfer_locks.setdefault(transfer_id, asyncio.Lock())
        async with lock:
            transfer = await self.repository.get(transfer_id)
            if transfer is None:
                raise KeyError(transfer_id)
            if transfer.state == TransferState.CONSOLIDATED:
                return ()

            if not await self.repository.cancel_with_execution_cleanup(
                transfer_id, expected_epoch=transfer.epoch, now=self.clock(), expected_demand=expected_demand,
            ):
                current = await self.repository.get(transfer_id)
                if not current or current.state != TransferState.CANCELLED:
                    raise TransferError(self._error(
                        Category.RESOURCE_STATE_CONFLICT, Stage.EXECUTION, domain=Domain.LIFECYCLE,
                        retryability=Retryability.NEVER,
                    ))

            challenge = await self.challenges.current(transfer_id)
            if challenge:
                await self.inputs.clear(challenge.id)
                await self.challenges.clear_transfer(transfer_id)
            await self.inputs.discard_transfer(transfer_id)

            return await self._cleanup_executions_pending(transfer_id=transfer_id)

    def _executor_cleanup_exception(self, executor_id: str, exc: Exception) -> NormalizedError:
        if isinstance(exc, TransferError):
            return exc.error
        native = unknown_failure(
            exc, integration_id=executor_id, domain=Domain.EXECUTOR, stage=Stage.CLEANUP,
        )
        return NormalizedError(
            Domain.CLEANUP, Category.REMOTE_CLEANUP_FAILED, Stage.CLEANUP,
            retryability=Retryability.BACKOFF,
            integration_id=executor_id, diagnostic=native.diagnostic,
        )

    def _execution_cleanup_poll_at(self, now: float) -> float:
        cadence = min(float(self.policy.resource_poll_interval), float(self.policy.max_retry_delay))
        return now + max(1.0, cadence)

    async def _cleanup_executions_pending(self, *, transfer_id: int | None = None):
        errors = []
        now = self.clock()
        for attempt, attempts, previous_error in await self.repository.pending_execution_cleanup(
            now, transfer_id=transfer_id,
        ):
            handle = attempt.handle
            poll_at = self._execution_cleanup_poll_at(now)
            if not await self.repository.claim_execution_cleanup(
                handle.attempt_id, now=now, lease_until=poll_at,
            ):
                continue

            executor = self.registry.executor_for_handle(handle)
            if executor is None:
                error = self._error(
                    Category.UNSUPPORTED_CAPABILITY, Stage.CLEANUP, domain=Domain.CLEANUP,
                    retryability=Retryability.NEVER,
                )
                await self.repository.execution_cleanup_retry(handle.attempt_id, error, poll_at)
                errors.append(error)
                continue

            cancel_attempted = False
            try:
                observed = await self._observe_execution(executor, handle)
                handle = observed.handle
                await self.repository.execution(observed)
                if observed.stopped:
                    await self._retire_stopped_execution_material(executor, replace(attempt, handle=handle))
                    await self.repository.execution_cleanup_complete(handle.attempt_id)
                    continue
                if observed.error is not None:
                    if observed.error.category == Category.EXECUTOR_UNAVAILABLE:
                        # Its runtime is not up (an integration that stops it while idle):
                        # this cleanup is work it is needed for.
                        self.runtime.wake(executor.descriptor.id)
                    await self.repository.execution_cleanup_retry(handle.attempt_id, observed.error, poll_at)
                    errors.append(observed.error)
                    continue

                destructive_allowed = attempts < max(1, self.policy.max_attempts)
                if destructive_allowed and previous_error is not None and attempts:
                    destructive_allowed = self.policy.retry(previous_error, attempts, now).automatic
                if not destructive_allowed:
                    error = previous_error or self._error(
                        Category.REMOTE_CLEANUP_FAILED, Stage.CLEANUP, domain=Domain.CLEANUP,
                        retryability=Retryability.BACKOFF,
                    )
                    await self.repository.execution_cleanup_retry(handle.attempt_id, error, poll_at)
                    continue

                if not await self.repository.execution_cleanup_attempt(handle.attempt_id):
                    continue
                cancel_attempted = True
                stopped = await self._cancel_execution(executor, handle)
                await self.repository.execution(stopped)
                await self.repository.outcome(attempt.transfer_id, self._cancellation_outcome(stopped),
                                              attempt_id=handle.attempt_id)
                if not stopped.stopped:
                    # Native stop is not proven (an unconfirmed or lost
                    # acknowledgement): cleanup authority is retained and the
                    # next pass reconciles by observation before cancelling again.
                    raise TransferError(stopped.error or self._error(
                        Category.REMOTE_CLEANUP_FAILED, Stage.CLEANUP, domain=Domain.CLEANUP,
                        retryability=Retryability.BACKOFF,
                    ))

                await self._retire_stopped_execution_material(executor, replace(attempt, handle=handle))
                await self.repository.execution_cleanup_complete(handle.attempt_id)
            except Exception as exc:
                error = self._executor_cleanup_exception(handle.executor_id, exc)
                retry_at = poll_at
                if cancel_attempted:
                    decision = self.policy.retry(error, attempts + 1, now)
                    if decision.retry_at is not None:
                        retry_at = decision.retry_at
                await self.repository.execution_cleanup_retry(handle.attempt_id, error, retry_at)
                errors.append(error)
        return tuple(errors)

    async def _delete_payload_pending(self, *, transfer_id: int | None = None) -> None:
        """Discharge the deletion of completed downloads a Delete asked for
        (``TransferRepository.discharge_payload_deletion``), on the same
        cadence and retry limit as every other cleanup of a deleted transfer."""
        now = self.clock()
        for attempt_id in await self.repository.pending_payload_deletion(now, transfer_id=transfer_id):
            outcome = await self.repository.discharge_payload_deletion(
                attempt_id, root=str(self.root), now=now, retry_at=self._execution_cleanup_poll_at(now),
                max_attempts=self.policy.max_attempts)
            left = {name: outcome[name] for name in ("kept", "failed", "pending") if outcome and outcome[name]}
            if left:
                logger.warning("downloaded files not deleted attempt=%s: %s", attempt_id, left)

    async def delete(self, transfer_id: int, *, remote=True, expected_demand=None, owned_cleanup=False,
                     payload=False):
        """``expected_demand``: the outstanding demand the delete was
        authorized against. The tombstone is the decisive write and checks it
        in its own transaction, so it comes first: a refused delete has
        changed nothing, and the transfer's input material is released only
        once it can no longer accept input. ``payload``: also delete the
        completed downloaded files; the answer then says what became of them
        (``payload_deletion_counts``)."""
        challenge = await self.challenges.current(transfer_id)
        await self.repository.delete(transfer_id, remote=remote, now=self.clock(), expected_demand=expected_demand,
                                     owned_cleanup=owned_cleanup, payload=payload)
        if challenge:
            await self.inputs.clear(challenge.id)
        await self.challenges.clear_transfer(transfer_id)
        await self.inputs.discard_transfer(transfer_id)
        await self._cleanup_executions_pending(transfer_id=transfer_id)
        await self._retire_detached_material(transfer_id)
        await self._delete_payload_pending(transfer_id=transfer_id)
        if remote:
            await self._cleanup_resources(transfer_id, explicit=True)
        elif owned_cleanup:
            # Retired by its final external demand: every resource of it --
            # the route's and each backup's -- that DownloadPulse created or
            # adopted is given back; nothing it merely observed.
            await self._cleanup_resources(transfer_id, explicit=False)
        return await self.repository.payload_deletion_counts(transfer_id) if payload else None

    async def retire_vacated_collection(self, transfer_id: int, *, expected_demand, settled=None) -> dict[int, str]:
        """Remove the empty folders of the transfer's completed material, once
        its caller has proven that every claim on the transfer
        (``expected_demand``, re-checked at commit) is a settled delivery:

        * a COLLECTION artifact's own folder;
        * for members fanned out of a manifest root (FILE material placed
          beneath the transfer's frozen ``collection_root``, transfer 661):
          each now-empty folder from a member's own folder up to and
          including that collection folder, deepest first -- never the
          download root, never anything outside the collection folder.

        Only material whose latest writer durably owned it (the same
        authority every material retirement requires), and only a folder
        empty at that instant: contents -- a copy-style import, a leftover,
        another member -- always keep it. ``settled(db)``: the caller's proof
        that those claims are still settled, re-evaluated inside each
        removal's own transaction (``repository.retire_vacated_directory``),
        which also keeps a folder another live transfer has material planned
        in. A folder already gone is ``absent``. Observational for the
        transfer: an outcome per artifact (a member's is its collection
        folder's), never a failure, retry or state change."""
        transfer = await self.repository.get(transfer_id)
        if transfer is None or transfer.state != TransferState.COMPLETED:
            return {}
        outcomes: dict[int, str] = {}
        collection = (Path(self.root) / transfer.collection_root
                      if transfer.collection_root and not transfer.collection_root_conflict else None)
        async with self._transfer_locks.setdefault(transfer_id, asyncio.Lock()):
            folders: dict[str, int] = {}                          # folder -> an artifact that proves it
            members: dict[int, str] = {}                          # member artifact -> its collection folder
            for artifact in await self.repository.artifacts(transfer_id):
                previous = await self.repository.previous_writer(artifact.id)
                if (artifact.state != "completed" or previous is None or not previous.owned
                        or previous.candidate is None or not artifact.target):
                    continue
                if previous.candidate.materialization == MaterializationKind.COLLECTION:
                    outcomes[artifact.id] = _vacancy(str(artifact.target)) or await self.repository.retire_vacated_directory(
                        artifact.id, root=str(self.root), target=str(artifact.target),
                        expected_demand=expected_demand, settled=settled)
                    continue
                if collection is None:
                    continue
                target = Path(artifact.target)
                try:
                    below = target.parent.relative_to(collection)
                except ValueError:
                    continue                                       # not beneath this transfer's folder
                if ".." in below.parts:
                    continue
                folder = target.parent
                while True:
                    folders.setdefault(str(folder), artifact.id)
                    if folder == collection:
                        break
                    folder = folder.parent
                members[artifact.id] = str(collection)
            done: dict[str, str] = {}
            for folder in sorted(folders, key=lambda item: item.count("/"), reverse=True):
                done[folder] = _vacancy(folder) or await self.repository.retire_vacated_directory(
                    folders[folder], root=str(self.root), target=folder, expected_demand=expected_demand,
                    settled=settled)
            for artifact_id, folder in members.items():
                outcomes[artifact_id] = done.get(folder, "absent")
        return outcomes

    async def _retire_detached_material(self, transfer_id: int) -> None:
        """A DELETED transfer's incomplete material that no writer holds any
        more (a DownloadPulse Pause fenced it, or it failed) is still
        DownloadPulse's to reclaim when -- and only when -- the artifact's latest
        writer durably owned it. Unowned material is never touched; a live
        writer's material is reclaimed by the execution-cleanup obligation.

        A Cancel leaves its stopped attempt bound as the artifact's execution
        and discharges that attempt's obligation without reclaiming anything
        (Cancel never reclaims). Such an execution holds nothing any more: it
        is detached exactly when its durable record says it can never acquire
        again -- it is the artifact's latest writer, its last observed state
        is a stopped one, and no cleanup obligation is open. A writer that may
        still be running, or whose stop is unconfirmed, keeps an open
        obligation and is left to it."""
        transfer = await self.repository.get(transfer_id)
        if transfer is None or transfer.state != TransferState.DELETED:
            return
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.state == "completed":
                continue
            previous = await self.repository.previous_writer(artifact.id)
            if previous is None or not previous.owned or previous.candidate is None:
                continue
            if artifact.execution is not None:
                status = await self.repository.execution_cleanup_status(artifact.execution.attempt_id)
                if (artifact.execution.attempt_id != previous.handle.attempt_id or status is None
                        or status["state"] in {"pending", "blocked"}
                        or status["execution_state"] not in {ExecutionState.SUCCEEDED, ExecutionState.FAILED,
                                                             ExecutionState.CANCELLED, ExecutionState.ABSENT}):
                    continue
            executor = self.registry.executor_for_handle(previous.handle)
            if executor is None:
                continue
            work = self._work(artifact, previous.candidate, previous.handle.attempt_id)
            await self._retire_execution_owned_material(artifact, work, self._footprint(executor, work),
                                                        prune_empty_parents=True)
            await self.repository.invalidate_material(artifact.id, "transfer_deleted")

    async def _cleanup_resources(self, transfer_id: int, *, explicit=False):
        for resource, state, pending in await self.repository.resources(transfer_id):
            if state == ResourceState.ABSENT:
                continue
            if not explicit and resource.ownership not in {Ownership.CREATED, Ownership.ADOPTED}:
                continue
            authority = CleanupAuthority.USER_REQUEST if explicit else CleanupAuthority.OWNED
            await self.repository.cleanup_intent(transfer_id, resource.id, authority)
        await self._cleanup_pending()

    # Upper bound on how long a DEAD cleanup owner (cancelled task, crash, an
    # exception between claim and finalization) can hold a claim: its heartbeat
    # stops with it, so the lease runs out and the ordinary cadence reclaims it.
    # Short enough that a fresh same-object transfer fenced behind it resumes
    # within a couple of minutes, with no restart and no operator action.
    CLEANUP_CLAIM_LEASE_SECONDS = 120.0
    # A LIVE owner is never reclaimed however long its provider call legitimately
    # runs: it renews the lease with its own token once a third of it has elapsed.
    # The renewal decision is taken on the engine clock; this is only how often
    # the running call's heartbeat looks at it.
    CLEANUP_HEARTBEAT_POLL_SECONDS = 1.0

    async def _cleanup_pending(self):
        """The ONE cleanup cadence. Every path that owes provider cleanup (delete,
        completion cleanup, restartable re-resolution, the scheduler tick) drains
        through here, and every outcome after a claim is acquired is finalized
        conditionally on that claim's token (see ``repository.claim_cleanup``)."""
        scan_now = self.clock()
        for transfer_id, resource, authority, attempts, binding_id in await self.repository.pending_cleanup(scan_now):
            provider = self.registry.providers.get(resource.provider_id)
            if provider is None:
                continue
            # The scan is one snapshot, but bindings are worked serially and an
            # earlier provider call may legitimately run longer than a whole lease.
            # Every lease therefore begins at the instant ITS claim is taken; a lease
            # dated from the scan could already be expired at birth and be reclaimed
            # by a competing worker before its first heartbeat.
            claim_now = self.clock()
            lease_until = claim_now + self.CLEANUP_CLAIM_LEASE_SECONDS
            token = await self.repository.claim_cleanup(binding_id, now=claim_now, lease_until=lease_until)
            if token is None:
                continue
            if not isinstance(provider, Cleanup):
                # No cleanup operation can ever act on this resource, so the
                # obligation is permanently unactionable: abandon it (evidence and
                # reason kept) rather than let the predecessor fence wait forever.
                await self.repository.cleanup_retry(binding_id, token, self._error(
                    Category.UNSUPPORTED_CAPABILITY, Stage.CLEANUP, domain=Domain.CLEANUP,
                    retryability=Retryability.NEVER,
                ), None)
                continue
            try:
                outcome = await self._run_owned_cleanup(
                    provider.cleanup(CleanupDirective(resource, CleanupAuthority(authority))),
                    binding_id, token, lease_until,
                )
            except _CleanupOwnershipLost:
                continue                    # the new owner drives it; this one finalizes nothing
            except Exception as exc:
                outcome = TransferOutcome(OutcomeKind.FAILURE, unknown_failure(exc,
                    integration_id=provider.descriptor.id, domain=Domain.CLEANUP, stage=Stage.CLEANUP))
            else:
                if not isinstance(outcome, TransferOutcome):
                    outcome = TransferOutcome(OutcomeKind.FAILURE, self._error(
                        Category.INVALID_ADAPTER_RESPONSE, Stage.CLEANUP, domain=Domain.PROVIDER,
                        retryability=Retryability.NEVER,
                    ))
            await self.repository.outcome(transfer_id, outcome)
            if outcome.kind in {OutcomeKind.SUCCESS, OutcomeKind.SKIPPED}:
                await self.repository.cleanup_complete(
                    binding_id, token, absent=resource if outcome.kind == OutcomeKind.SUCCESS else None,
                )
            else:
                error = outcome.error or self._error(Category.REMOTE_CLEANUP_FAILED, Stage.CLEANUP, domain=Domain.CLEANUP)
                decision = self.policy.retry(error, attempts + 1, self.clock())
                await self.repository.cleanup_retry(binding_id, token, error, decision.retry_at)

    async def _run_owned_cleanup(self, operation, binding_id: str, token: str, held_until: float):
        """Run one provider cleanup call while its owner heartbeats the lease, so
        the claim represents live ownership: at most ONE cleanup call is ever in
        flight for a binding. If the owner is cancelled the heartbeat stops with
        it (the lease then expires and the cadence reclaims); if the heartbeat
        finds the claim was lost, the call is aborted and ``_CleanupOwnershipLost``
        is raised instead of returning an outcome."""
        state = {"lost": False}
        call = asyncio.ensure_future(operation)
        beat = asyncio.ensure_future(self._hold_cleanup_lease(binding_id, token, held_until, call, state))
        try:
            result = await call
            if state["lost"]:
                # The heartbeat aborted this call, but the provider swallowed the
                # cancellation and returned anyway. Ownership already moved on, so
                # that outcome must never be recorded.
                raise _CleanupOwnershipLost()
            return result
        except asyncio.CancelledError:
            if state["lost"]:
                raise _CleanupOwnershipLost() from None
            raise
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    async def _hold_cleanup_lease(self, binding_id: str, token: str, held_until: float, call, state) -> None:
        lease = self.CLEANUP_CLAIM_LEASE_SECONDS
        while True:
            await asyncio.sleep(self.CLEANUP_HEARTBEAT_POLL_SECONDS)
            now = self.clock()
            if now < held_until - lease * 2 / 3:
                continue
            try:
                renewed = await self.repository.renew_cleanup_claim(
                    binding_id, token, now=now, lease_until=now + lease,
                )
            except Exception:
                renewed = None                     # transient store failure: retry on the next beat
            if renewed:
                held_until = now + lease
            elif renewed is False or now >= held_until:
                # Ownership is lost (taken over, or the lease ran out unrenewed): stop
                # acting on the resource rather than run beside the new owner.
                state["lost"] = True
                call.cancel()
                return

    async def cleanup_pending(self):
        """Retry durable cleanup intents; this never invents cleanup authority."""
        await self._cleanup_pending()

    async def reconcile_inventory(self, *, on_readiness=None):
        """Missing from an incomplete inventory is never evidence of absence.

        ``on_readiness``: the caller's scheduler wake, called at once after
        each committed write that made a live transfer's backup newly
        AVAILABLE (``repository.inventory_observation``) -- never after the
        whole scan, which may still be waiting on another provider. It is
        only a scheduling hint: the coordinator's readiness promotion
        re-reads and re-decides everything."""
        reports = []
        for provider in self.registry.providers.values():
            if not provider.descriptor.enabled or not isinstance(provider, Inventory):
                continue
            try:
                snapshot = await provider.inventory()
            except Exception as exc:
                reports.append(unknown_failure(exc, integration_id=provider.descriptor.id, domain=Domain.PROVIDER, stage=Stage.RECONCILIATION))
                continue
            if snapshot.error:
                reports.append(snapshot.error)
                continue
            known = {resource.id: transfer.id for transfer in await self.repository.active()
                     for resource, _state, _pending in await self.repository.resources(transfer.id)}
            for item in snapshot.observations:
                if item.resource.id in known:
                    # A backup this inventory found newly AVAILABLE is
                    # readiness recorded outside a coordinator pass: its
                    # commit wakes the coordinator now (a running cycle, and
                    # the caller's scheduler), not at its next poll or at the
                    # end of this scan.
                    if await self.repository.inventory_observation(known[item.resource.id], item.resource,
                                                                   item.state):
                        self._resolution_opportunity(known[item.resource.id])
                        if on_readiness is not None:
                            on_readiness()
                elif item.request:
                    # Inventory is evidence that a resource exists, never new
                    # demand for one DownloadPulse already bound -- by a live
                    # transfer or by one that was deleted, withdrawn or
                    # finished (its native identity, never its content hash).
                    # A deleted transfer's resource that is still listed is
                    # owed again what its Delete authorized.
                    held = await self.repository.historical_binding(item.resource.id)
                    if held is not None:
                        if str(held["status"]) == "deleted":
                            authority = terminal_cleanup_authority(held["status"], held["delete_remote"])
                            if authority is not None:
                                await self.repository.rearm_retired_cleanup(
                                    held["binding_id"], item.state, authority, now=self.clock())
                        continue
                    # The operator's per-provider choice ("Import Downloads
                    # Started Elsewhere", ``imports_account_inventory``): off,
                    # an account download this installation never bound is
                    # left to whoever started it. A provider that declares
                    # nothing keeps the inherited behaviour (import).
                    if not getattr(provider, "imports_account_inventory", True):
                        continue
                    try:
                        transfer = await self.submit((item.request,), name=item.name, source="inventory",
                                                     independent=False, observed=(item.resource, item.state))
                    except KnownProviderResource:
                        continue                                  # bound meanwhile: decided at admission
                    # A transfer this observation created was bound in its own
                    # admission commit (``repository.admit``): admission and
                    # binding are one transition, so a resource another owner
                    # takes meanwhile never leaves an unbound import behind. An
                    # existing import the observation converged on is adopted
                    # by the one adoption transition (inventory-created imports
                    # only, live, fence-honouring). Either is then normalized by
                    # the same post-binding selection owner as every binding.
                    root = next((record for record in await self.repository.requests(transfer.id)
                                 if record.parent_id is None), None)
                    bound = root is not None and root.resource is not None and root.resource.id == item.resource.id
                    if bound or await self.repository.adopt_inventory_resource(transfer.id, item.resource, item.state):
                        root = next((record for record in await self.repository.requests(transfer.id)
                                     if record.parent_id is None), None)
                        if root is not None:
                            await self._secure_root_selection(root, provider, item)
        return tuple(reports)
