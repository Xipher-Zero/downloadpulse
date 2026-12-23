"""Canonical recovery-execution and lifecycle-convergence coordinator.

Single production owner for the durable-claim recovery coordinator and
trigger adapters: every recovery trigger (``AUTO_RETRY``, ``USER_RETRY``,
``RESUME``, ``STARTUP_RECONCILE``, ``PROVIDER_RECOVERY``,
``EXECUTOR_RECOVERY``, ``USER_CANDIDATE_SWITCH``) enters ``recover_artifact``
or ``activate_candidate_command``, both fenced by the same exclusive
``transfers.recovery_repository.TransferRepository.claim_recovery`` system.
The universal ``TransferPolicy.recover`` remains the only recovery-policy
owner; this class owns application/execution of that decision, not policy
itself.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace

from core.localization import CodedValueError
from transfers.candidate_activation import ActivationResult, activate_candidate, resolve_candidate_index, retire_writer
from transfers.cohorts import reopen_unverified_associations, unverified_association_count
from transfers.contracts import CandidateRefresh, CandidateRefreshContinuation, ResourceLookup
from transfers.engine import TransferEngine as _QualifiedTransferEngine
from transfers.errors import (
    Category, Domain, NormalizedError, Origin, Retryability, Stage, TransferError,
    unknown_failure,
)
from transfers.filesystem import payload_facts
from transfers.models import (
    Artifact, CleanupAuthority, ExecutionControl, ExecutionHandle, ExecutionObservation, ExecutionState,
    ExecutionSubject, ExecutorRuntimeCapability, MaterializationAdmissionKind, Ownership,
    OutcomeKind, PauseIntent, ResolutionAttempt, ResolutionResult, ResourceState, TransferOutcome, TransferState,
)
from transfers.policy import RecoveryAction, TERMINAL_TRANSFER_STATES, failure_signature, remote_source_pressure
from transfers.recovery_execution import SOURCE_ATTACHED_WAKE, RecoveryClaim, RecoveryTrigger, trigger_authority
from transfers.size_evidence import reported_sizes_compatible


_INFRASTRUCTURE_CATEGORIES = frozenset({
    Category.PROVIDER_UNAVAILABLE,
    Category.EXECUTOR_UNAVAILABLE,
    Category.ORPHANED_RESOURCE,
    Category.DISK_FULL,
    Category.LOCAL_RESOURCE_EXHAUSTED,
    Category.APPLICATION_STORAGE_FULL,
    Category.APPLICATION_STORAGE_READ_ONLY,
    Category.APPLICATION_STORAGE_UNAVAILABLE,
    Category.DOWNLOAD_STORAGE_FULL,
    Category.DOWNLOAD_STORAGE_READ_ONLY,
    Category.DOWNLOAD_STORAGE_UNAVAILABLE,
    Category.PATH_UNAVAILABLE,
})
# A Resume-time source transition refused only because something newer holds
# the artifact (a claim, an intent, a still-starting writer): nothing changed,
# and the next Resume convergence tries again.
_TRANSIENT_HANDOFF_REFUSALS = frozenset({
    "claim_not_current", "execution_changed_concurrently", "writer_start_in_flight", "commit_conflict",
})
# The triggers at which a writer found ABSENT is detached and rebuilt from DP
# material instead of handed to recovery as an orphan, by the durable state it
# last had (``_retire_lost_writer``): Resume, of a writer Pause parked; startup
# reconciliation, of any nonterminal writer of the previous process -- whose
# rebuild counts against the no-progress budget but is never delayed
# (``_plan_after_reconcile``). Any other ABSENT is an orphan.
_LOST_WRITER_PRIOR_STATES = {
    RecoveryTrigger.RESUME: frozenset({ExecutionState.PAUSED}),
    RecoveryTrigger.STARTUP_RECONCILE: frozenset({
        ExecutionState.QUEUED, ExecutionState.RUNNING, ExecutionState.PAUSED, ExecutionState.UNKNOWN,
    }),
}


@dataclass(frozen=True)
class _Step:
    handled: bool
    applied: bool
    action: str
    reason: str
    outcome: str
    candidate_changed: bool = False
    reconstruction_reason: str | None = None
    retirement_reason: str | None = None


@dataclass(frozen=True)
class RecoveryWakeReport:
    """What one broad recovery wake pass actually did.

    ``considered`` is how many quiesced artifacts the canonical wake decision
    reached at all; ``applied`` is how many of them the canonical recovery owner
    reports it made legal progress on. An artifact that policy correctly leaves
    parked is neither an action nor an error -- it is simply not applied.
    """
    considered: int = 0
    applied: int = 0
    errors: tuple[NormalizedError, ...] = ()


# An artifact whose execution is live is being delivered right now by its bound
# executor; the provider's contribution (resolving the candidate) is already
# behind it. These are the canonical in-flight artifact states.
_DELIVERY_UNDERWAY_STATES = frozenset({"queued", "downloading", "unknown", "verifying", "paused"})


def _provider_continuation_required(artifact) -> bool:
    """Whether this artifact still needs work FROM A PROVIDER.

    Administrative disablement may park a provider continuation, but only a
    continuation that is genuinely still required. Two cases need nothing
    further from a provider, and both are read from canonical facts rather
    than from a new durable field:

    * the logical delivery obligation is already durably SATISFIED -- the
      artifact is ``completed``, the same fact parent aggregation itself votes
      on (``_repository_base.aggregate_lifecycle`` discharges a logical slot on
      ``item.state == "completed"``);
    * delivery is already UNDERWAY -- the artifact holds a live execution bound
      to an executor, so the candidate is resolved and the provider has nothing
      left to contribute to it.

    Everything else -- no execution to continue, a failed execution needing a
    fresh candidate, a refresh -- genuinely needs a provider, and stays parked
    while the integration is disabled.

    Routing eligibility and delivery truth are separate facts: this predicate
    decides only whether a provider is still NEEDED, never whether one may be
    newly selected. `claimants()`, `provider_for()` and new-work eligibility
    are untouched.
    """
    if getattr(artifact, "state", "") == "completed":
        return False
    if getattr(artifact, "execution", None) is not None and artifact.state in _DELIVERY_UNDERWAY_STATES:
        return False
    return True


class TransferEngine(_QualifiedTransferEngine):
    """Single production owner for every recovery trigger and the durable
    recovery-execution/lifecycle-convergence coordinator (DP 1.0.12 leveling
    remediation, ARCH-001)."""

    # ------------------------------------------------------------------
    # Startup / static classification helpers
    # ------------------------------------------------------------------

    async def initialize(self):
        result = await super().initialize()
        existing = set()
        for transfer in await self.repository.active():
            for artifact in await self.repository.artifacts(transfer.id):
                # A completed artifact is settled: startup has nothing of it to
                # recover, even while its transfer still has unfinished files
                # (as Pause and Resume already skip it).
                if artifact.state == "completed":
                    continue
                existing.add(artifact.id)
                await self._reconcile_startup_material(artifact)
        self._startup_recovery_artifacts = existing
        return result

    async def _reconcile_startup_material(self, artifact: Artifact) -> None:
        """Startup reconciliation of DP material truth with the payload now on
        disk (nothing uncheckpointed was ever stored, so IN_FLIGHT is already
        UNKNOWN). Only material DP holds VALID is examined; the same one
        reconciliation owner runs again before any continuation."""
        state = await self.repository.material_state(artifact.id)
        if state is None or not state.valid:
            return
        facts = await asyncio.to_thread(payload_facts, artifact.target, state.valid)
        await self.repository.reconcile_material(artifact.id, artifact.target, facts)

    @staticmethod
    def _candidate(artifact: Artifact):
        if not artifact.candidates:
            return None
        if artifact.selected < 0 or artifact.selected >= len(artifact.candidates):
            return None
        return artifact.candidates[artifact.selected]

    def _provider_wait_error(self, candidate) -> NormalizedError:
        return NormalizedError(
            Domain.PROVIDER,
            Category.PROVIDER_UNAVAILABLE,
            Stage.RECONCILIATION,
            retryability=Retryability.BACKOFF,
            origin=Origin.CORE,
            integration_id=candidate.provider_id if candidate else "",
        )

    def _dispatch_readiness(self, candidate) -> str | None:
        """The one verdict of the readiness gates every dispatch path (and the
        waiting-work fact) applies to a selected candidate, in their order --
        ``"provider"`` (its provider is not enabled), ``"executor"`` (no
        executor claims it), ``"expired"`` -- or ``None``. Pure: it decides;
        each caller acts on it."""
        if not self._candidate_provider_enabled(candidate):
            return "provider"
        if not self.registry.claimants(ExecutionSubject.of(candidate)):
            return "executor"
        if self._candidate_past_expiry(candidate):
            return "expired"
        return None

    async def _quota_held(self, artifact: Artifact, candidate, *, reserve: bool) -> bool:
        """The provider quota gate: whether ``artifact`` may not ask through
        ``candidate`` now. Dispatch ``reserve``s the one requalification turn
        it is given (``_quota_admit``); the waiting-work fact only asks."""
        if reserve:
            return await self._quota_admit(artifact, candidate) is not None
        return await self.repository.quota_would_admit(self._quota_keys(candidate), artifact.id, self.clock()) is not None

    async def _quota_admit(self, artifact: Artifact, candidate) -> float | None:
        """The provider quota gate before asking a provider for a dispatch:
        ``None`` when ``artifact`` may ask through ``candidate`` now (no hold,
        or this artifact now holds the one requalification turn of every due
        hold), else until when it may not."""
        return await self.repository.quota_admission(
            self._quota_keys(candidate), artifact.id, self.clock(),
            lease_seconds=self.policy.quota_probe_lease_seconds)

    async def executors_with_waiting_work(self) -> frozenset[str]:
        """The executor identities a queued artifact waits for: one the next
        dispatch would hand to that executor were its runtime ready. The same
        gate functions every dispatch path reads (``_dispatch``, this class's
        pre-gate, ``_dispatch_claimed``), reads only -- the transfer admitted
        (not terminal, not paused, not globally paused) and dispatch permitted;
        queued, no execution, due; the selected candidate's provider enabled,
        its first claimant this identity, not expired, its quota not held;
        no failed route replacement; materialization authorized (PROCEED).
        Deliberately a superset of what dispatch admits: capacity, queue rank,
        possession, fresh-material issuance and ``prepare`` are not asked --
        a full slot keeps the executor's runtime up for the work behind it."""
        if not self.dispatch_permitted:
            return frozenset()
        now, waiting = self.clock(), set()
        for transfer in await self.repository.active():
            if not await self._live(transfer.id, admission=True):
                continue
            for artifact in await self.repository.artifacts(transfer.id):
                if (artifact.state != "queued" or artifact.execution is not None or artifact.retry_at > now
                        or not 0 <= artifact.selected < len(artifact.candidates)):
                    continue
                candidate = artifact.candidates[artifact.selected]
                claimants = self.registry.claimants(ExecutionSubject.of(candidate))
                if not claimants:
                    continue
                identity = str(claimants[0].descriptor.id)
                if identity in waiting:
                    continue                                  # identity first: each answered once
                if (self._dispatch_readiness(candidate) is not None
                        or await self._quota_held(artifact, candidate, reserve=False)
                        or await self.repository.route_replacement_failure(artifact.id) is not None
                        or (await self.repository.materialization_authorization(artifact)).kind
                        != MaterializationAdmissionKind.PROCEED):
                    continue
                waiting.add(identity)
        return frozenset(waiting)

    @staticmethod
    def _executor_wait_error(executor_id: str = "") -> NormalizedError:
        return NormalizedError(
            Domain.EXECUTOR,
            Category.EXECUTOR_UNAVAILABLE,
            Stage.RECONCILIATION,
            retryability=Retryability.AFTER_RESOURCE_CHANGE,
            origin=Origin.CORE,
            integration_id=executor_id,
        )

    @staticmethod
    def _orphaned_error(executor_id: str = "") -> NormalizedError:
        return NormalizedError(
            Domain.RECONCILIATION,
            Category.ORPHANED_RESOURCE,
            Stage.RECONCILIATION,
            retryability=Retryability.BACKOFF,
            origin=Origin.CORE,
            integration_id=executor_id,
        )

    @staticmethod
    def _failure_identity(
        artifact: Artifact,
        error: NormalizedError,
        observed: ExecutionObservation | None = None,
        *,
        occurrence: str | None = None,
    ) -> str:
        """Which failure this is, for ``record_source_failure_once``: the same
        identity is the same failure, counted once. An execution's failure is
        its attempt's. Before any execution exists, a provider's refusal of a
        new dispatch (``occurrence``: the dispatching claim's generation and
        the refused candidate) is one occurrence of the ``no-execution``
        failure (``#<occurrence>``), so consecutive refusals of the same
        source each spend the same-source budget once; a report without an
        occurrence is the one last counted."""
        attempt = artifact.execution.attempt_id if artifact.execution else "no-execution"
        completed = observed.progress.completed_bytes if observed is not None else 0
        identity = f"{attempt}:{completed}:{failure_signature(error)}"
        return f"{identity}#{occurrence}" if occurrence is not None and not artifact.execution else identity

    def _counts_recovery_failure(self, error: NormalizedError, *, observed: ExecutionObservation | None = None) -> bool:
        """Whether this failure consumes the source's bounded no-progress
        budget. Infrastructure never does -- except the one case whose
        category is infrastructure but whose history is not: a
        current-generation attempt this engine admitted that then disappeared
        (``_owned_disappearance``) is a failure of the selected execution
        path, exactly like any other execution failure. A historical handle
        found missing after a restart stays reconciliation."""
        if error.domain == Domain.LOCAL_RESOURCE:
            return False
        if error.category == Category.ORPHANED_RESOURCE and self._owned_disappearance(observed):
            return True
        if error.category in _INFRASTRUCTURE_CATEGORIES:
            return False
        return True

    async def _finish_claim(
        self,
        claim: RecoveryClaim,
        *,
        action: str,
        reason: str,
        outcome: str,
        artifact: Artifact | None = None,
        candidate_changed: bool = False,
        reconstruction_reason: str | None = None,
        retirement_reason: str | None = None,
    ) -> bool:
        execution_attempt = None
        execution_identity = None
        candidate_id = None
        if artifact is not None:
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if current is not None:
                artifact = current
            if artifact.execution is not None:
                execution_attempt = artifact.execution.attempt_id
                execution_identity = artifact.execution.executor_id
            candidate = self._candidate(artifact)
            candidate_id = candidate.id if candidate is not None else None
        return await self.repository.finish_recovery_claim(
            claim,
            action=action,
            reason=reason,
            outcome=outcome,
            execution_attempt=execution_attempt,
            execution_identity=execution_identity,
            candidate_id=candidate_id,
            candidate_changed=candidate_changed,
            reconstruction_reason=reconstruction_reason,
            retirement_reason=retirement_reason,
        )

    # ------------------------------------------------------------------
    # Claim coalescing (same-task nested recovery reuses the active claim)
    # ------------------------------------------------------------------

    def _claim_maps(self):
        claims = getattr(self, "_phase3_active_claims", None)
        if claims is None:
            claims = self._phase3_active_claims = {}
        steps = getattr(self, "_phase3_nested_steps", None)
        if steps is None:
            steps = self._phase3_nested_steps = {}
        return claims, steps

    # ------------------------------------------------------------------
    # Artifact reference / decision-step plumbing
    # ------------------------------------------------------------------

    async def _artifact_ref(self, artifact: Artifact | int) -> Artifact | None:
        if not isinstance(artifact, int):
            return artifact
        for transfer in await self.repository.active():
            found = next(
                (item for item in await self.repository.artifacts(transfer.id) if item.id == artifact),
                None,
            )
            if found is not None:
                return found
        return None

    async def _decision_step(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        error: NormalizedError,
        *,
        observed: ExecutionObservation | None = None,
        count_failure: bool,
        force_provider_not_ready: bool = False,
        force_executor_not_ready: bool = False,
        force_storage_not_ready: bool = False,
        outcome: str = "decision_applied",
        retirement_reason: str | None = None,
        refused_candidate: str | None = None,
        undelayed: bool = False,
    ) -> _Step:
        applied, action, reason, candidate_changed = await self._decide_and_apply(
            claim,
            artifact,
            error,
            observed=observed,
            count_failure=count_failure,
            force_provider_not_ready=force_provider_not_ready,
            force_executor_not_ready=force_executor_not_ready,
            force_storage_not_ready=force_storage_not_ready,
            refused_candidate=refused_candidate,
            undelayed=undelayed,
        )
        return _Step(
            True,
            applied,
            action,
            reason,
            outcome if applied else "not_applied",
            candidate_changed,
            retirement_reason=retirement_reason,
        )

    async def _waited_out_refusal(self, artifact: Artifact, error: NormalizedError) -> str | None:
        """The identity of the renewal due when the selected candidate's own
        stated lifetime ended while the file waited out a remote-pressure
        refusal, else ``None``. Once for each refusal: a renewal that failed,
        or brought material no attempt could use in time, is new evidence and
        takes the ordinary expiry path, as does an expiry the source reports."""
        candidate = self._candidate(artifact)
        if (error.category != Category.CANDIDATE_EXPIRED or error.stage != Stage.CANDIDATE_PREPARATION
                or artifact.state == "refresh_pending" or candidate is None
                or not self._candidate_past_expiry(candidate)):
            return None
        _refusals, attempt = await self.repository.source_refusals(artifact.id, str(candidate.id))
        if attempt is None:
            return None
        identity = f"waited-out:{attempt}"
        stored = await self.repository.recovery_context(artifact.id)
        return None if identity in str(stored.get("last_refresh_decision_id") or "") else identity

    async def _decide_and_apply(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        error: NormalizedError,
        *,
        observed: ExecutionObservation | None = None,
        count_failure: bool,
        force_provider_not_ready: bool = False,
        force_executor_not_ready: bool = False,
        force_storage_not_ready: bool = False,
        refused_candidate: str | None = None,
        undelayed: bool = False,
    ) -> tuple[bool, str, str, bool]:
        """Use canonical policy; this method owns application context, not policy.

        ``refused_candidate``: ``error`` is the bound provider's refusal of
        fresh execution material for that candidate, asked for by a dispatch
        under ``claim`` (``ProviderIssuanceRefusal``) -- one new failure
        occurrence, however often this claim reports it, and attributed to the
        candidate refused even when a decision has since selected another.

        ``undelayed``: the failure counts and the policy decides as for any
        other, but a retry it would only delay (its ``retry_backoff``) is made
        now -- startup's rebuild of a lost writer (``_plan_after_reconcile``).
        A spent budget still decides what it always does."""
        error = self.policy.compatibility(error)
        occurrence = f"{claim.generation}/{refused_candidate}" if refused_candidate is not None else None
        failure_identity = self._failure_identity(artifact, error, observed, occurrence=occurrence)
        completed_bytes = observed.progress.completed_bytes if observed is not None else 0
        renewal = await self._waited_out_refusal(artifact, error)
        refusal: TransferOutcome | None = None
        if renewal is not None:
            # The candidate's lifetime ended while it only waited: a renewal,
            # not a failure -- one for each refusal waited out.
            failure_identity = renewal
        elif count_failure and remote_source_pressure(error):
            # The source refuses for now: transparent to every failure and
            # refresh budget. This attempt's outcome is recorded with the
            # decision about it, once (``record_phase3_decision``).
            refusal = TransferOutcome(OutcomeKind.FAILURE, error)
        elif count_failure:
            _failures, _refreshes, consumed = await self.repository.record_source_failure_once(
                artifact.id, error, failure_identity,
            )
            if consumed:
                await self.repository.outcome(
                    artifact.transfer_id,
                    TransferOutcome(OutcomeKind.FAILURE, error),
                    attempt_id=artifact.execution.attempt_id if artifact.execution else None,
                )

        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None:
            return False, RecoveryAction.RECONCILE.value, "artifact_disappeared", False
        next_index = await self._next_alternate_index(current)
        candidate = self._candidate(current)
        provider = self.registry.providers.get(candidate.provider_id) if candidate else None
        can_refresh = bool(
            provider and provider.descriptor.enabled and isinstance(provider, CandidateRefresh)
        )
        context = await self._recovery_context(
            current,
            can_refresh=can_refresh,
            has_alternate=next_index is not None,
        )
        context = replace(
            context,
            provider_ready=False if force_provider_not_ready else context.provider_ready,
            executor_ready=False if force_executor_not_ready else context.executor_ready,
            storage_ready=False if force_storage_not_ready else context.storage_ready,
            input_required=current.state == "input_required",
            expired_while_waiting=renewal is not None,
            # A fact, not a decision: only bytes the executor itself reported
            # for this attempt. A missing observation, or one synthesized
            # because the executor could not report (UNKNOWN/ABSENT), carries a
            # default zero that is NOT an observed zero.
            observed_completed_bytes=(
                observed.progress.completed_bytes
                if observed is not None
                and observed.state not in {ExecutionState.UNKNOWN, ExecutionState.ABSENT}
                else None
            ),
        )
        decision = self.policy.recover(error, context, self.clock())
        if undelayed and decision.quiescence_reason == "retry_backoff":
            decision = replace(decision, retry_at=self.clock(), quiescence_reason=None, wake_condition=None)
        decision_id = f"{current.id}:{context.recovery_epoch}:{failure_identity}:{decision.action.value}"
        attempt_id = artifact.execution.attempt_id if artifact.execution else None
        if not await self.repository.record_phase3_decision(
            claim,
            decision_id=decision_id,
            action=decision.action.value,
            reason=decision.reason,
            error=error,
            completed_bytes=completed_bytes,
            outcome=refusal,
            attempt_id=attempt_id,
            occurrence=attempt_id or f"{current.id}:{context.recovery_epoch}:{failure_identity}",
        ):
            return False, decision.action.value, decision.reason, False
        applied = await self._apply_recovery_decision(
            claim,
            current,
            error,
            decision,
            decision_id=decision_id,
            next_index=next_index,
        )
        if applied and next_index is None and decision.quiescence_reason == "recovery_exhausted":
            # A source may have joined the file while this decision, taken
            # without it, was being applied: it is owed the same new decision.
            parked = await self._current_artifact(current.transfer_id, current.id)
            if parked is not None and await self._next_alternate_index(parked) is not None:
                await self.repository.reopen_exhausted_artifact(current.id)
        return applied, decision.action.value, decision.reason, (
            decision.action == RecoveryAction.TRY_ALTERNATE_CANDIDATE and applied
        )

    # States in which the native writer is confirmed to have actually
    # stopped producing bytes -- the only states safe to detach/deauthorize
    # from (Gate 9 revision-4 rejection finding 2). QUEUED/RUNNING/
    # PAUSED/UNKNOWN must never reach ``_retire_stale_materialization``: the
    # native process may still be live and would be orphaned (DB association
    # dropped while the writer keeps running untracked).
    _STALE_RETIREMENT_CONFIRMED_TERMINAL_STATES = frozenset({
        ExecutionState.CANCELLED, ExecutionState.ABSENT, ExecutionState.FAILED, ExecutionState.SUCCEEDED,
    })

    # Explicit outcomes for ``_retire_stale_execution`` (Gate 9 revision-5
    # rejection finding 2): the caller must be able to tell confirmed
    # detachment apart from every case where the native writer's stopped
    # state could not be proven, so it never records "retired" provenance
    # for a retirement that did not actually happen.
    _RETIRED = "retired"
    _DEFERRED = "deferred"
    _CLAIM_LOST = "claim_lost"

    async def _cancel_and_confirm_stopped(
        self, claim: RecoveryClaim, artifact: Artifact, executor,
    ) -> tuple[str, ExecutionObservation | None]:
        """Single fenced cancel/confirm primitive shared by STALE retirement
        (``_retire_stale_execution``) and HOLD's unpausable-executor
        retirement (``_park_existing_execution``) -- Gate 9 revision-6
        rejection findings 1/2: neither caller may declare a native writer
        quiesced/retired while it may still be productive, and both must
        close the same claim-loss window.

        Proves, via a terminal observation whose handle matches the
        execution being retired, that the native writer actually stopped --
        a terminal state reported for a different handle proves nothing
        about THIS writer. The claim is revalidated once before the first
        native operation and once more immediately before returning
        ``_RETIRED`` (i.e. immediately before any caller's durable
        detach/requeue mutation), closing the window between those two
        checks where a concurrent owner (e.g. a pause/resume control call)
        could invalidate the fence mid-flight -- the earlier revision only
        checked before the first operation, so a claim lost during
        cancel/observe could still let the stale owner perform the
        detach/requeue afterward.

        Returns ``(_RETIRED, confirmed_observation)`` only when cancellation
        succeeded AND a matching-handle terminal observation was persisted
        AND the claim was still current immediately afterward;
        ``(_DEFERRED, None)`` when the writer's stopped state could not be
        (yet) proven; ``(_CLAIM_LOST, observation_or_None)`` when the fence
        was lost at any point -- the factual terminal observation may still
        have been persisted (truthful executor state), but callers must NOT
        treat ``_CLAIM_LOST`` as license to apply their own policy/lifecycle
        mutation.
        """
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return self._CLAIM_LOST, None
        handle = artifact.execution
        try:
            # The executor reports observed stop truth, never a bare
            # acknowledgement; a terminal state reported against any other
            # handle is refused by the one acceptance function.
            confirmed = await self._cancel_execution(executor, handle)
        except TransferError:
            return self._DEFERRED, None
        await self.repository.outcome(
            artifact.transfer_id, self._cancellation_outcome(confirmed), attempt_id=handle.attempt_id,
        )
        await self.repository.execution(confirmed)
        if confirmed.state not in self._STALE_RETIREMENT_CONFIRMED_TERMINAL_STATES:
            # UNKNOWN or still-active: cannot yet prove the writer stopped.
            return self._DEFERRED, confirmed
        # Revalidate immediately before the caller's durable detach/requeue
        # mutation -- the factual terminal observation above is already
        # persisted regardless of this outcome.
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return self._CLAIM_LOST, confirmed
        return self._RETIRED, confirmed

    async def _retire_stale_execution(self, claim: RecoveryClaim, artifact: Artifact) -> str:
        """Cancel an execution superseded by a newer materialization
        authority (STALE admission, specification section 7.5) and requeue
        its request for reconciliation against current authorized state --
        the same cancel-and-reconcile primitives ``_park_existing_execution``
        already uses when a blocker makes an execution unpausable, never a
        new selection-specific retirement path.

        Detach/deauthorize/requeue runs ONLY after ``_cancel_and_confirm_
        stopped`` reports ``_RETIRED`` -- a lost claim, a missing executor, a
        cancel failure, a handle mismatch, or a nonterminal (UNKNOWN/still-
        active) post-cancel observation all leave the artifact's execution
        association untouched instead -- STALE keeps blocking generation-B
        reconstruction regardless (admission compares against the transfer's
        independently-tracked current generation, not this helper's
        completion), so nothing unauthorized can dispatch while retirement is
        retried on the next reconciliation pass.

        Gate 9 revision-7 rejection: the mutation itself
        (``TransferRepository.retire_stale_materialization_if_claim_current``)
        re-verifies the SAME claim token/generation atomically, inside the
        SAME transaction as the detach/release/requeue write -- closing the
        window between "the claim was current when checked" and "the mutation
        actually committed" where a concurrent recovery owner (e.g. a
        pause/resume fence) could advance ``recovery_generation`` in between
        and let a now-stale caller still perform the durable mutation.

        Returns ``_RETIRED`` only when detach actually happened, ``_DEFERRED``
        when the writer's stopped state could not be (yet) proven, or
        ``_CLAIM_LOST`` when the fence was lost (either during cancel/observe,
        or atomically at the final detach/requeue commit) -- callers must use
        this result rather than assuming a call to this method retired
        anything.
        """
        if artifact.execution is None:
            # No executor association exists at all -- nothing to orphan.
            # Still atomically claim-fenced: a claim lost since this helper
            # was entered must not let a stale owner requeue the request.
            if not await self.repository.retire_stale_materialization_if_claim_current(
                claim, artifact.id, artifact.transfer_id, artifact.request_id,
            ):
                return self._CLAIM_LOST
            return self._RETIRED
        executor = self.registry.executor_for_handle(artifact.execution)
        if executor is None:
            # Cannot confirm the native writer stopped without an executor;
            # preserve the association/fence rather than detach blind.
            return self._DEFERRED
        result, _confirmed = await self._cancel_and_confirm_stopped(claim, artifact, executor)
        if result != self._RETIRED:
            return result
        if not await self.repository.retire_stale_materialization_if_claim_current(
            claim, artifact.id, artifact.transfer_id, artifact.request_id,
        ):
            return self._CLAIM_LOST
        return self._RETIRED

    async def _dispatch_claimed(self, claim: RecoveryClaim, artifact: Artifact) -> bool:
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return False
        transfer = await self.repository.get(artifact.transfer_id)
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if transfer is None or current is None or transfer.paused or await self.repository.globally_paused():
            return False
        if current.state == "completed":
            return True
        if current.execution is not None:
            # Universal execution-admission invariant (Workstream A,
            # specification section 7.5): an existing execution handle is not
            # proof of authorization. A superseded manifest generation can
            # never resume/reuse as "already fine."
            admission = await self.repository.materialization_authorization(current)
            if admission.kind == MaterializationAdmissionKind.HOLD:
                return False
            if admission.kind == MaterializationAdmissionKind.STALE:
                await self._retire_stale_execution(claim, current)
                return False
            return True
        candidate = self._candidate(current)
        if candidate is None:
            await self.repository.artifact_state(current.id, "unresolved", release=True)
            await self.repository.retry_requests(current.transfer_id, request_id=current.request_id)
            return True
        if self._dispatch_readiness(candidate) is not None:
            return False
        if await self._quota_held(current, candidate, reserve=True):
            # Its provider quota scope is held: the scheduler's dispatch
            # routes it to recovery, which goes on elsewhere or waits.
            return False
        # This dispatch runs under the recovery claim that decided to reuse the
        # same candidate: the one place a native-assisted retry may hand the
        # previous (already fenced) attempt's native state to the new attempt.
        await super()._dispatch(current, retry_from=await self._native_retry_predecessor(current, candidate),
                                reason=claim.trigger.value)
        return True

    async def _native_retry_predecessor(self, artifact: Artifact, candidate) -> ExecutionHandle | None:
        """The previous attempt a native-assisted retry may continue: this
        artifact's most recent attempt, for the same candidate identity, whose
        normal control authority is already revoked and whose native work is
        terminal-but-unsuccessful. ``None`` when core did not decide a
        same-candidate retry of such an attempt, or when the selected claimant
        does not declare native-assisted retry."""
        claimants = self.registry.claimants(ExecutionSubject.of(candidate))
        if not claimants or not claimants[0].capabilities.native_assisted_retry:
            return None
        latest = None
        for attempt in await self.repository.executions(artifact.transfer_id):
            if attempt.artifact_id == artifact.id:
                latest = attempt
        if (latest is None or latest.state not in {"failed", "cancelled", "absent"} or latest.candidate is None
                or str(latest.candidate.id) != str(candidate.id)
                or await self.repository.authorize_execution(latest.handle, "observe")):
            return None
        return latest.handle

    async def _refresh_claimed(
        self, claim: RecoveryClaim, artifact: Artifact,
    ) -> tuple[bool, str, NormalizedError | None]:
        """Single-flight refresh with a renewed fence immediately before mutation.

        Every reason this method can return is one of exactly three kinds,
        each proven rather than assumed (DP 1.0.12 canonical lifecycle/
        recovery/completion rework, CANON-001 closure, Gate 9 revision 8 --
        two reviews found successive reasons here silently classified as
        "self-resolves on a later tick" with nothing to actually cause that):

        1. Genuinely self-resolving without any decision or durable state
           change, because something ELSE already made the condition
           obsolete: ``refresh_not_pending`` (the artifact left
           ``refresh_pending`` via a different path -- there is nothing left
           for this call to do). ``claim_lost``/``claim_lost_after_refresh``
           (a concurrent claim now owns this artifact's recovery; ITS own
           progress, not another tick of this one, is what moves things
           forward). ``refresh_replay_conflict``/``refresh_candidate_conflict``
           (a concurrent writer already applied a different, valid outcome
           for this exact decision).
        2. A real, potentially-persistent failure of the refresh RESULT,
           carried in the third element as a ``NormalizedError`` so the one
           caller (``_plan_after_reconcile``) can re-enter the ordinary
           decision cycle (``policy.recover``, which already has bounded,
           budget-aware handling for expiry/integrity-class errors) instead
           of leaving the artifact stuck in ``refresh_pending`` forever:
           ``refresh_failed`` (the provider call itself failed),
           ``refresh_result_empty`` (succeeded but returned nothing),
           ``refresh_candidate_expired`` (returned an already-expired
           candidate), ``refresh_size_mismatch`` (returned a
           size-incompatible candidate), and ``refresh_unsupported`` (the
           bound provider does not implement ``CandidateRefresh`` at all --
           a permanent fact about this exact candidate, mapped to the same
           ``CANDIDATE_EXPIRED``-shaped error ``manual_failover
           ._refresh_exact`` already uses for the identical structural case,
           so both refresh entry points treat "this provider cannot refresh
           this candidate" identically). None of these self-resolve merely
           by trying again unchanged.
        3. A durable but non-error-shaped disposition applied directly by
           this method's caller rather than through ``policy.recover``
           (there is no candidate-level policy question to ask -- either
           there is no candidate/provenance to act on, or the artifact's OWN
           bounded budget for this decision is already spent):
           ``candidate_missing`` (no selected candidate at all),
           ``candidate_origin_missing`` (the candidate exists but its
           provenance/origin record does not -- a durable data-shape gap,
           not a retryable fact), and ``refresh_budget_exhausted`` (this
           decision's one-time refresh reservation is already consumed;
           the budget does not replenish by ticking again). All three are
           parked by the caller exactly like ``refresh_outcome_unknown``
           (``_park_existing_execution(reason="recovery_exhausted",
           wake="operator_retry")`` + ``WAIT_FOR_OPERATOR``), and
           ``provider_unavailable`` is applied via ``_decision_step``'s
           existing ``force_provider_not_ready`` path (the SAME
           ``quiescence_reason="provider_disabled"``/
           ``wake_condition="provider_enabled"`` mechanism proven by
           ``test_provider_disablement_is_quiescent_and_reenable_wakes_
           same_work``) -- both are real, durably wakeable dispositions,
           never a silent no-op.
        """
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None or current.state != "refresh_pending":
            return False, "refresh_not_pending", None
        candidate = self._candidate(current)
        if candidate is None:
            return False, "candidate_missing", None
        provider = self.registry.providers.get(candidate.provider_id)
        if provider is None or not provider.descriptor.enabled:
            return False, "provider_unavailable", None
        if not isinstance(provider, CandidateRefresh):
            return False, "refresh_unsupported", self._error(
                Category.CANDIDATE_EXPIRED, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                retryability=Retryability.AFTER_RERESOLUTION,
            )
        origin = await self.canonical.origin_for(current, candidate)
        if origin is None:
            return False, "candidate_origin_missing", None
        record = origin.request
        context = await self.repository.recovery_context(current.id)
        decision_id = str(context.get("recovery_decision_id") or "")
        decision_key = decision_id or f"legacy:{current.id}:{int(context.get('recovery_epoch') or 0)}:refresh"
        # A refresh this artifact already asked for and the provider is still
        # preparing (``CandidateRefreshContinuation``) is continued, never
        # started again: whatever trigger reached it (its own poll, Resume,
        # Retry, startup) the provider is handed the persisted resource.
        # Only the same request, provider and candidate continue it; past its
        # deadline only the decision that started it ends it (a later decision
        # -- a new recovery after the generation is gone -- starts afresh). One
        # merely recorded for a then-busy artifact (``adopted``) past its
        # deadline is abandoned, never this refresh's failure.
        pending = await self.repository.refresh_preparation(current.id)
        if pending is not None:
            if (isinstance(provider, CandidateRefreshContinuation) and pending["resource"] is not None
                    and pending["request_id"] == str(record.id)
                    and pending["provider_id"] == provider.descriptor.id
                    and pending["candidate_id"] == str(candidate.id)
                    and (self.clock() < pending["deadline"]
                         or (pending["decision_id"] == decision_key and not pending.get("adopted")))):
                return await self._continue_refresh_preparation(
                    claim, current, origin, candidate, provider, pending, decision_key)
            await self.repository.end_refresh_preparation(current.id, pending["attempt_id"])
        if not decision_id:
            decision_id = decision_key
            if not await self.repository.record_phase3_decision(
                claim,
                decision_id=decision_id,
                action=RecoveryAction.REFRESH_CANDIDATE.value,
                reason="legacy_refresh_pending",
            ):
                return False, "claim_lost", None
            if not await self.repository.reserve_recovery_refresh(
                claim,
                decision_id,
                limit=max(1, self.policy.refreshes_per_recovery_epoch),
            ):
                return False, "refresh_budget_exhausted", None

        state = await self.repository.begin_recovery_refresh(
            claim, record, provider.descriptor.id, decision_id,
        )
        if state is None:
            return False, "claim_lost", None
        attempt_id = state["attempt_id"]
        attempt = ResolutionAttempt(attempt_id, record.id, provider.descriptor.id, "started")

        if not state["created"]:
            if state.get("state") != "succeeded":
                return False, "refresh_outcome_unknown", None
            candidates = await self.repository.resolved_candidates(record.id)
            if not candidates:
                return False, "refresh_result_empty", self._error(
                    Category.NO_TRANSFER_CANDIDATE, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                )
            if any(item.expires_at is not None and item.expires_at <= self.clock() for item in candidates):
                return False, "refresh_candidate_expired", self._error(
                    Category.CANDIDATE_EXPIRED, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                    retryability=Retryability.AFTER_RERESOLUTION,
                )
            replacement_size = candidates[0].expected_bytes
            if (
                current.expected_bytes > 0
                and replacement_size > 0
                and not reported_sizes_compatible(current.expected_bytes, replacement_size)
            ):
                return False, "refresh_size_mismatch", self._error(
                    Category.SIZE_MISMATCH, Stage.CANDIDATE_PREPARATION, domain=Domain.INTEGRITY,
                )
            if not await self.repository.renew_recovery_claim(
                claim, self.clock(), lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
            ):
                return False, "claim_lost", None
            if not await self.canonical.refresh_candidate(current, origin, candidate, candidates):
                return False, "refresh_replay_conflict", None
            size = current.expected_bytes if current.expected_bytes > 0 else replacement_size
            # The selection is the one refresh_candidate settled (by identity).
            await self.repository.artifact_state(current.id, "queued", expected_bytes=max(0, size))
            await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
            await self.repository.clear_recovery_quiescence(claim)
            return True, "refresh_replayed", None

        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return False, "claim_lost", None
        bound_candidate = replace(candidate, refresh_request=await self._with_context(record.transfer_id,
                                                                                       record.resolvable))
        try:
            result = self._authoritative_provider_result(
                provider.descriptor.id,
                await provider.refresh(bound_candidate),
                request_kind=record.resolvable.kind,
                lan_host=await self._consented_lan_host(record),
            )
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc,
                integration_id=provider.descriptor.id,
                domain=Domain.PROVIDER,
                stage=Stage.CANDIDATE_PREPARATION,
            )
            result = ResolutionResult(ResourceState.UNKNOWN, error=error)

        if self._refresh_preparing_answer(provider, result):
            # The provider is legitimately still preparing the replacement:
            # persisted, the core deadline fixed now, nothing waited for.
            return await self._hold_refresh_preparation(
                claim, current, candidate, attempt_id, result, decision_id,
                deadline=self.clock() + float(result.preparation_deadline_seconds))
        return await self._refresh_answer(claim, current, origin, candidate, attempt, result, decision_id)

    async def _hold_refresh_preparation(self, claim, current, candidate, attempt_id: str,
                                        result: ResolutionResult, decision_id: str, *, deadline: float):
        """Persist the pending answer and wait off every shared resource: the
        artifact stays ``refresh_pending`` until core's next poll (its ordinary
        resource cadence, never past the deadline) and holds no execution,
        resolution slot or lock meanwhile. Consumes no failure and no further
        refresh: the epoch's one refresh is this one, still in progress."""
        retry_at = min(self.clock() + max(1.0, float(self.policy.resource_poll_interval)), float(deadline))
        if not await self.repository.hold_refresh_preparation(
                claim, attempt_id, result, deadline=deadline, decision_id=decision_id,
                candidate_id=str(candidate.id), retry_at=retry_at):
            return False, "claim_lost_after_refresh", None
        return False, "refresh_preparing", None

    async def _continue_refresh_preparation(self, claim, current, origin, candidate, provider, pending, decision_id):
        """One core turn of a pending refresh preparation: past core's deadline
        the refresh fails truthfully; before its next poll nothing happens;
        otherwise the provider reads the persisted preparation once."""
        record = origin.request
        if self.clock() >= pending["deadline"]:
            error = NormalizedError(
                Domain.RESOLUTION, Category.RESOLUTION_TEMPORARILY_FAILED, Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.AFTER_RERESOLUTION, origin=Origin.CORE,
                integration_id=provider.descriptor.id,
                diagnostic="the provider did not finish preparing the replacement before its deadline",
            )
            await self.repository.end_refresh_preparation(current.id, pending["attempt_id"], error=error)
            return False, "refresh_failed", error
        if current.retry_at > self.clock():
            return False, "refresh_preparing", None
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return False, "claim_lost", None
        bound_candidate = replace(candidate, refresh_request=await self._with_context(record.transfer_id,
                                                                                       record.resolvable))
        try:
            result = self._authoritative_provider_result(
                provider.descriptor.id,
                await provider.refresh_prepared(bound_candidate, pending["resource"]),
                request_kind=record.resolvable.kind,
                lan_host=await self._consented_lan_host(record),
            )
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(
                exc, integration_id=provider.descriptor.id, domain=Domain.PROVIDER,
                stage=Stage.CANDIDATE_PREPARATION,
            )
            result = ResolutionResult(ResourceState.UNKNOWN, error=error)
        if self._refresh_preparing_answer(provider, result, continuing=True):
            return await self._hold_refresh_preparation(
                claim, current, candidate, pending["attempt_id"], result, decision_id,
                deadline=pending["deadline"])
        if result.error or not result.candidates:
            # The preparation ended without a replacement: this refresh's
            # failure, recorded on its attempt -- the request already resolved
            # and stays as it is (it is never re-resolved, so never decomposed).
            error = result.error or self._error(
                Category.NO_TRANSFER_CANDIDATE, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION)
            await self.repository.end_refresh_preparation(current.id, pending["attempt_id"], error=error)
            return False, "refresh_failed" if result.error else "refresh_result_empty", error
        if not await self.repository.end_refresh_preparation(current.id, pending["attempt_id"], reopen=True):
            return False, "claim_lost_after_refresh", None
        attempt = ResolutionAttempt(pending["attempt_id"], record.id, provider.descriptor.id, "started")
        return await self._refresh_answer(claim, current, origin, candidate, attempt, result, decision_id)

    async def _refresh_answer(self, claim, current, origin, candidate, attempt, result: ResolutionResult,
                              decision_id: str):
        """The refresh's answer, applied exactly as it always was."""
        await self.repository.resolution(attempt, result)
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return False, "claim_lost_after_refresh", None
        if result.error:
            await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
            return False, "refresh_failed", result.error
        if not result.candidates:
            await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
            return False, "refresh_result_empty", self._error(
                Category.NO_TRANSFER_CANDIDATE, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
            )
        if any(item.expires_at is not None and item.expires_at <= self.clock() for item in result.candidates):
            await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
            return False, "refresh_candidate_expired", self._error(
                Category.CANDIDATE_EXPIRED, Stage.CANDIDATE_PREPARATION, domain=Domain.RESOLUTION,
                retryability=Retryability.AFTER_RERESOLUTION,
            )
        replacement_size = result.candidates[0].expected_bytes
        if (
            current.expected_bytes > 0
            and replacement_size > 0
            and not reported_sizes_compatible(current.expected_bytes, replacement_size)
        ):
            await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
            return False, "refresh_size_mismatch", self._error(
                Category.SIZE_MISMATCH, Stage.CANDIDATE_PREPARATION, domain=Domain.INTEGRITY,
            )
        if not await self.repository.renew_recovery_claim(
            claim, self.clock(), lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
        ):
            return False, "claim_lost_after_refresh", None
        if not await self.canonical.refresh_candidate(current, origin, candidate, result.candidates):
            return False, "refresh_candidate_conflict", None
        size = current.expected_bytes if current.expected_bytes > 0 else replacement_size
        # The selection is the one refresh_candidate settled (by identity).
        await self.repository.artifact_state(current.id, "queued", expected_bytes=max(0, size))
        await self.repository.clear_recovery_refresh_inflight(claim, decision_id)
        await self.repository.clear_recovery_quiescence(claim)
        return True, "refresh_applied", None

    async def _plan_after_reconcile(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        trigger: RecoveryTrigger,
        error: NormalizedError | None,
        observed: ExecutionObservation | None,
        retirement_reason: str | None,
        *,
        refused_candidate: str | None = None,
    ) -> _Step:
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None:
            return _Step(True, False, RecoveryAction.RECONCILE.value,
                         "artifact_disappeared", "terminal_or_missing")
        stored = await self.repository.recovery_context(current.id)
        if stored.get("quiescence_reason") == "recovery_exhausted" and trigger != RecoveryTrigger.USER_RETRY:
            return _Step(True, True, RecoveryAction.WAIT_FOR_OPERATOR.value,
                         "recovery_exhausted", "operator_wait",
                         retirement_reason=retirement_reason)

        blocked_retry_at = max(
            float(stored.get("blocked_retry_at") or 0),
            float(current.retry_at or 0)
            if stored.get("quiescence_reason") == "retry_backoff" else 0.0,
        )
        if blocked_retry_at > self.clock():
            await self.repository.transition_recovery(
                current.id,
                "recovery_wait",
                error=current.error,
                retry_at=blocked_retry_at,
                quiescence_reason="retry_backoff",
                wake_condition=f"retry_at:{blocked_retry_at}",
            )
            return _Step(True, True, RecoveryAction.BACKOFF.value,
                         "backoff_still_active", "retry_backoff",
                         retirement_reason=retirement_reason)

        if (stored.get("wake_condition") == SOURCE_ATTACHED_WAKE and error is None and current.error is not None
                and trigger != RecoveryTrigger.USER_RETRY):
            # Another proven source joined the file after its recovery was
            # exhausted (``reopen_exhausted_recovery``): the policy decides
            # again from the recorded failure, which is not a new one.
            return await self._decision_step(
                claim, current, current.error, count_failure=False, retirement_reason=retirement_reason)

        if current.state == "refresh_pending":
            refreshed, refresh_reason, refresh_error = await self._refresh_claimed(claim, current)
            if refreshed:
                return _Step(True, True, RecoveryAction.REFRESH_CANDIDATE.value,
                             refresh_reason, "refresh_applied",
                             candidate_changed=True,
                             retirement_reason=retirement_reason)
            if refresh_reason == "refresh_preparing":
                # The provider is still preparing the replacement: a durable
                # wait at core's cadence (``_hold_refresh_preparation``), not a
                # failure, and not the operator's.
                return _Step(True, True, RecoveryAction.REFRESH_CANDIDATE.value,
                             refresh_reason, "provider_preparing",
                             retirement_reason=retirement_reason)
            if refresh_reason in {
                "refresh_outcome_unknown", "refresh_budget_exhausted",
                "candidate_missing", "candidate_origin_missing",
            }:
                # DP 1.0.12 canonical lifecycle/recovery/completion rework
                # (CANON-001 closure, Gate 9 revision 8): none of these four
                # is a candidate-level policy question `policy.recover` can
                # meaningfully answer -- there is no candidate/provenance to
                # act on, or this decision's own bounded refresh reservation
                # is already spent and does not replenish by ticking again
                # (a review correctly rejected leaving `refresh_budget_
                # exhausted` classified as self-resolving). Park exactly like
                # the pre-existing `refresh_outcome_unknown` case: a durable,
                # explicitly wakeable operator-wait, never a silent no-op.
                await self._park_existing_execution(
                    claim, current, reason="recovery_exhausted", wake="operator_retry",
                )
                return _Step(True, False, RecoveryAction.WAIT_FOR_OPERATOR.value,
                             refresh_reason, refresh_reason,
                             retirement_reason=retirement_reason)
            if refresh_reason == "provider_unavailable":
                # Reuse the SAME durably-wakeable provider-quiescence path
                # `_reconcile_current` already uses elsewhere in this class
                # (`force_provider_not_ready=True` -> `quiescence_reason=
                # "provider_disabled"` / `wake_condition="provider_enabled"`,
                # proven by test_provider_disablement_is_quiescent_and_
                # reenable_wakes_same_work) rather than a bespoke park or a
                # silent no-op.
                candidate = self._candidate(current)
                return await self._decision_step(
                    claim, current, self._provider_wait_error(candidate),
                    count_failure=False,
                    force_provider_not_ready=True, outcome="provider_wait",
                    retirement_reason=retirement_reason,
                )
            if refresh_error is not None:
                # DP 1.0.12 canonical lifecycle/recovery/completion rework
                # (CANON-001 closure): a genuine, potentially-persistent
                # factual failure of the refresh RESULT itself -- the
                # provider call failed (`refresh_failed`), returned nothing
                # (`refresh_result_empty`), returned an already-expired
                # candidate (`refresh_candidate_expired`), returned a
                # size-incompatible candidate (`refresh_size_mismatch`), or
                # the bound provider does not implement `CandidateRefresh`
                # at all (`refresh_unsupported`, Gate 9 revision 8) -- is a
                # real, actionable failure of this recovery
                # attempt. It must re-enter the ordinary decision cycle
                # (`policy.recover`, which already has bounded, budget-aware
                # handling for expiry/integrity-class errors) so the artifact
                # can retry, switch candidates, or (once every alternative is
                # exhausted) reach a deliberate terminal/wait disposition,
                # exactly like any other execution failure. Without this, the
                # artifact was left stuck in refresh_pending forever with no
                # further progress or wake mechanism -- a genuine gap this
                # CANON-001 closure surfaced (by removing the lower,
                # non-claim-fenced stack's different, working remote-source
                # retry/refresh path that had been masking it for any test
                # built on that composition) and fixes here rather than
                # leaving unfixed.
                return await self._decision_step(
                    claim, current, refresh_error, count_failure=True,
                    retirement_reason=retirement_reason,
                )
            return _Step(True, False, RecoveryAction.REFRESH_CANDIDATE.value,
                         refresh_reason, refresh_reason,
                         retirement_reason=retirement_reason)

        if (error is None and retirement_reason == "startup_writer_lost" and observed is not None
                and current.state != "paused"):
            # Startup found the previous process's writer gone and detached it
            # (``_retire_lost_writer``): its rebuild counts against the
            # source's no-progress budget as that attempt's orphaning, but is
            # never delayed. A normal restart resumes at once; a crash loop
            # around one writer that never progresses spends the budget and
            # ends where the policy ends any spent budget (Requires attention).
            lost = self._orphaned_error(observed.handle.executor_id)
            return await self._decision_step(
                claim,
                replace(current, execution=observed.handle),     # the failure is that attempt's
                lost,
                observed=observed,
                count_failure=True,
                retirement_reason=retirement_reason,
                undelayed=True,
            )

        if error is not None:
            return await self._decision_step(
                claim,
                current,
                error,
                observed=observed,
                count_failure=self._counts_recovery_failure(error, observed=observed),
                retirement_reason=retirement_reason,
                refused_candidate=refused_candidate,
            )

        if stored.get("quiescence_reason") in {
            "provider_disabled", "executor_unavailable", "storage_unavailable", "retry_backoff", "provider_quota",
        }:
            await self.repository.clear_recovery_quiescence(claim)

        if not current.candidates:
            await self.repository.artifact_state(current.id, "unresolved", release=True)
            await self.repository.retry_requests(
                current.transfer_id,
                request_id=current.request_id,
                reset_budget=trigger == RecoveryTrigger.USER_RETRY,
            )
            return _Step(True, True, RecoveryAction.RECONCILE.value,
                         "request_reresolution_required", "request_requeued",
                         retirement_reason=retirement_reason)

        candidate = self._candidate(current)
        if candidate is not None and self._candidate_past_expiry(candidate):
            expiry = NormalizedError(
                Domain.RESOLUTION,
                Category.CANDIDATE_EXPIRED,
                Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.AFTER_RERESOLUTION,
                origin=Origin.CORE,
                integration_id=candidate.provider_id,
            )
            return await self._decision_step(
                claim,
                current,
                expiry,
                count_failure=True,
                retirement_reason=retirement_reason,
            )

        history = await self.repository.executions(current.transfer_id)
        reconstructed = any(item.artifact_id == current.id for item in history)
        await self.repository.artifact_state(current.id, "queued", error=None, retry_at=0)
        current = await self._current_artifact(current.transfer_id, current.id)
        if current is None:
            return _Step(True, False, RecoveryAction.RECONCILE.value,
                         "artifact_disappeared", "terminal_or_missing")
        dispatched = await self._dispatch_claimed(claim, current)
        return _Step(
            True,
            dispatched,
            RecoveryAction.RECONCILE.value,
            "existing_candidate_reused",
            "execution_reused_or_dispatched" if dispatched else "dispatch_blocked",
            reconstruction_reason="no_current_execution_after_reconciliation" if reconstructed else None,
            retirement_reason=retirement_reason,
        )

    # ------------------------------------------------------------------
    # Existing-execution settlement (park/retire while a blocker applies)
    # ------------------------------------------------------------------

    async def _park_existing_execution(
        self,
        claim: RecoveryClaim,
        artifact,
        *,
        reason: str,
        wake: str,
        retry_at: float = 0.0,
    ) -> bool:
        """Park without losing reusable native work; retire only when pause is impossible."""
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None:
            return False
        if current.execution is None:
            return await self._settle_parked_execution(
                claim, current, reason=reason, wake=wake, retry_at=retry_at,
            )

        executor = self.registry.executor_for_handle(current.execution)
        if executor is None:
            return await self.repository.record_recovery_quiescence(
                claim,
                reason=reason,
                wake_condition=wake,
                blocked_retry_at=retry_at,
            )
        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
            return False
        observed = await self._observe_execution(executor, current.execution)
        handle = observed.handle

        if observed.resumable:
            if executor.capabilities.per_execution_pause:
                if observed.state != ExecutionState.PAUSED:
                    if ExecutionControl.PAUSE not in self._controls(executor, observed):
                        # Pausable in general but not right now: never guess
                        # and never retire a live writer for it -- keep it
                        # owned and let the next pass converge.
                        await self.repository.execution(observed)
                        return False
                    if not await self.repository.recovery_claim_current(claim, now=self.clock()):
                        return False
                    observed = await self._accept_observation(handle, await executor.pause(handle))
                await self.repository.execution(observed)
                return await self.repository.record_recovery_quiescence(
                    claim,
                    reason=reason,
                    wake_condition=wake,
                    blocked_retry_at=retry_at,
                )

            # A blocker requires productive execution to stop. If this executor
            # cannot pause, retirement is necessary; cancellation does not delete
            # the artifact target or partial bytes. Gate 9 revision-6 rejection
            # finding 1: this must never declare the writer quiesced while it
            # may still be productive, so it uses the SAME fenced cancel/confirm
            # primitive ``_retire_stale_execution`` uses rather than a looser
            # local cancel-then-proceed sequence -- only a confirmed, matching-
            # handle terminal observation (with the claim still current
            # immediately beforehand) reaches the park/settle mutation below.
            result, _confirmed = await self._cancel_and_confirm_stopped(claim, current, executor)
            if result != self._RETIRED:
                # Not (yet) confirmed stopped, or the fence was lost -- leave
                # the association untouched; the next reconciliation pass
                # retries rather than parking a possibly-still-live writer.
                return False
            await self.repository.record_phase3_application(
                claim,
                action=RecoveryAction.RECONCILE.value,
                reason=reason,
                retirement_reason=f"{reason}:executor_not_pausable",
                partial_preserved=True,
            )
            current = await self._current_artifact(current.transfer_id, current.id)
            if current is None:
                return False
            return await self._settle_parked_execution(
                claim, current, reason=reason, wake=wake, retry_at=retry_at,
            )

        if observed.state == ExecutionState.UNKNOWN:
            await self.repository.execution(observed)
            return await self.repository.record_recovery_quiescence(
                claim,
                reason=reason,
                wake_condition=wake,
                blocked_retry_at=retry_at,
            )

        await self.repository.execution(observed)
        current = await self._current_artifact(current.transfer_id, current.id)
        if current is None:
            return False
        return await self._settle_parked_execution(
            claim, current, reason=reason, wake=wake, retry_at=retry_at,
        )

    async def _settle_parked_execution(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        *,
        reason: str,
        wake: str,
        retry_at: float = 0.0,
    ) -> bool:
        """Final settlement once any resumable/pausable execution has already
        been converged by ``_park_existing_execution`` above: observe a
        remaining terminal execution once more, then durably record the
        parked/retired outcome."""
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None:
            return False
        if current.execution is not None:
            executor = self.registry.executor_for_handle(current.execution)
            observed = None
            if executor is not None:
                if not await self.repository.recovery_claim_current(claim, now=self.clock()):
                    return False
                try:
                    observed = await self._observe_execution(executor, current.execution)
                except TransferError:
                    observed = None
                if observed is not None and observed.state == ExecutionState.UNKNOWN:
                    observed = None
            if observed is not None:
                if observed.resumable and executor.capabilities.per_execution_pause:
                    if observed.state != ExecutionState.PAUSED:
                        if ExecutionControl.PAUSE not in self._controls(executor, observed):
                            # Not pausable right now: stay owned, unsettled.
                            await self.repository.execution(observed)
                            return False
                        if not await self.repository.recovery_claim_current(claim, now=self.clock()):
                            return False
                        observed = await self._accept_observation(
                            observed.handle, await executor.pause(observed.handle))
                    await self.repository.execution(observed)
                    await self.repository.record_recovery_quiescence(
                        claim,
                        reason=reason,
                        wake_condition=wake,
                        blocked_retry_at=max(
                            float(retry_at or 0),
                            float((await self.repository.recovery_context(current.id)).get("blocked_retry_at") or 0),
                        ),
                    )
                    return True
                if observed.state in {
                    ExecutionState.FAILED,
                    ExecutionState.ABSENT,
                    ExecutionState.CANCELLED,
                    ExecutionState.SUCCEEDED,
                }:
                    await self.repository.execution(observed)
                    current = await self._current_artifact(current.transfer_id, current.id)
                    if current is None:
                        return False
            elif executor is None:
                await self.repository.record_recovery_quiescence(
                    claim,
                    reason=reason,
                    wake_condition=wake,
                    blocked_retry_at=max(
                        float(retry_at or 0),
                        float((await self.repository.recovery_context(current.id)).get("blocked_retry_at") or 0),
                    ),
                )
                return True
        state = "error" if reason == "recovery_exhausted" else "recovery_wait"
        # Gate 9 revision-7 rejection: pass ``claim`` through so this final
        # park/settle mutation is atomically claim-fenced too -- not only the
        # "no other active execution" check ``transition_recovery`` already
        # performed. This closes the same window for the unpausable-HOLD path
        # (reached via ``_park_existing_execution`` -> ``_cancel_and_confirm_
        # stopped`` -> here) that ``_retire_stale_execution`` closes for
        # STALE: a claim lost after ``_cancel_and_confirm_stopped`` already
        # returned ``_RETIRED`` must not let this settlement commit.
        applied = await self.repository.transition_recovery(
            current.id,
            state,
            error=current.error,
            retry_at=retry_at,
            quiescence_reason=reason,
            wake_condition=wake,
            claim=claim,
        )
        if applied and retry_at:
            await self.repository.record_recovery_quiescence(
                claim,
                reason=reason,
                wake_condition=wake,
                blocked_retry_at=retry_at,
            )
        return applied

    # ------------------------------------------------------------------
    # Executor truth reconciliation
    # ------------------------------------------------------------------

    async def _reconcile_current(
        self,
        claim: RecoveryClaim,
        artifact,
        trigger: RecoveryTrigger,
        error: NormalizedError | None,
        observed: ExecutionObservation | None,
    ):
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        transfer = await self.repository.get(artifact.transfer_id)
        if current is None or transfer is None or transfer.state in TERMINAL_TRANSFER_STATES:
            return None, error, observed, _Step(
                True, False, RecoveryAction.RECONCILE.value,
                "terminal_or_missing", "terminal_or_missing",
            ), None

        authority = trigger_authority(trigger)
        if authority.reset_exhaustion:
            await self.repository.reset_retry_budget(current.id)
            current = await self._current_artifact(current.transfer_id, current.id)
            if current is None:
                return None, error, observed, _Step(
                    True, False, RecoveryAction.RECONCILE.value,
                    "artifact_disappeared", "terminal_or_missing",
                ), None

        if transfer.paused and trigger != RecoveryTrigger.RESUME:
            if current.execution is not None:
                executor = self.registry.executor_for_handle(current.execution)
                if executor is not None:
                    await self._converge_execution(current, executor)
            return current, error, observed, _Step(
                True, True, RecoveryAction.RECONCILE.value,
                "paused_intent_current", "paused",
            ), None

        if current.state == "input_required":
            input_error = error or NormalizedError(
                Domain.REQUEST,
                Category.CREDENTIAL_MISSING,
                Stage.QUEUE,
                retryability=Retryability.AFTER_REAUTH,
                origin=Origin.CORE,
            )
            step = await self._decision_step(
                claim, current, input_error, count_failure=False, outcome="input_required",
            )
            return current, input_error, observed, step, None

        executor = None
        retirement_reason = None
        factual_terminal_error = False
        if current.execution is not None:
            executor = self.registry.executor_for_handle(current.execution)
            if executor is not None:
                if observed is None:
                    observed = await self._observe_execution(executor, current.execution)
                else:
                    observed = await self._accept_observation(current.execution, observed)
                current = replace(current, execution=observed.handle)

                if observed.state == ExecutionState.SUCCEEDED:
                    if not self._verification_rejected(current, observed.handle.attempt_id):
                        await self._execution_result(current, executor, observed)
                    current = await self._current_artifact(current.transfer_id, current.id)
                    if current is None:
                        return None, error, observed, _Step(
                            True, False, RecoveryAction.RECONCILE.value,
                            "artifact_disappeared", "terminal_or_missing",
                        ), None
                    if current.state == "completed":
                        return current, None, observed, _Step(
                            True, True, RecoveryAction.RECONCILE.value,
                            "execution_completed", "execution_completed",
                            retirement_reason="execution_succeeded",
                        ), "execution_succeeded"
                    if current.error is not None:
                        error = current.error
                        factual_terminal_error = True
                    retirement_reason = "execution_succeeded_but_verification_failed"

                elif (trigger in _LOST_WRITER_PRIOR_STATES
                      and await self._retire_lost_writer(
                          current, observed, prior_states=_LOST_WRITER_PRIOR_STATES[trigger])):
                    # Resume found the job Pause parked gone, or startup found
                    # the previous process's writer gone: no orphan backoff --
                    # a fresh writer continues from DP material (startup's
                    # rebuild is counted, ``_plan_after_reconcile``).
                    current = await self._current_artifact(current.transfer_id, current.id)
                    if current is None:
                        return None, error, observed, _Step(
                            True, False, RecoveryAction.RECONCILE.value,
                            "artifact_disappeared", "terminal_or_missing",
                        ), None
                    retirement_reason = ("parked_writer_lost" if trigger == RecoveryTrigger.RESUME
                                         else "startup_writer_lost")

                elif observed.state in {
                    ExecutionState.FAILED, ExecutionState.ABSENT, ExecutionState.CANCELLED,
                }:
                    await self.repository.execution(observed)
                    current = await self._current_artifact(current.transfer_id, current.id)
                    if current is None:
                        return None, error, observed, _Step(
                            True, False, RecoveryAction.RECONCILE.value,
                            "artifact_disappeared", "terminal_or_missing",
                        ), None
                    retirement_reason = f"execution_{observed.state.value}"
                    factual_terminal_error = observed.state != ExecutionState.CANCELLED
                    if observed.state == ExecutionState.ABSENT:
                        error = error or self._orphaned_error(observed.handle.executor_id)
                    elif observed.state == ExecutionState.FAILED:
                        error = error or observed.error or NormalizedError(
                            Domain.EXECUTOR,
                            Category.TRANSFER_FAILED,
                            Stage.EXECUTION,
                            retryability=Retryability.BACKOFF,
                            origin=Origin.EXECUTOR,
                            integration_id=observed.handle.executor_id,
                        )

                elif observed.state == ExecutionState.UNKNOWN:
                    await self.repository.execution(observed)
                    error = error or observed.error or NormalizedError(
                        Domain.RECONCILIATION,
                        Category.RECONCILIATION_FAILED,
                        Stage.RECONCILIATION,
                        retryability=Retryability.BACKOFF,
                        origin=Origin.CORE,
                        integration_id=current.execution.executor_id,
                    )

        candidate = self._candidate(current)
        provider_ready = candidate is None or self._candidate_provider_enabled(candidate)
        if not provider_ready:
            wait_error = error or self._provider_wait_error(candidate)
            step = await self._decision_step(
                claim,
                current,
                wait_error,
                observed=observed if factual_terminal_error else None,
                count_failure=factual_terminal_error and self._counts_recovery_failure(wait_error, observed=observed),
                force_provider_not_ready=True,
                outcome="provider_wait",
                retirement_reason=retirement_reason,
            )
            return current, wait_error, observed, step, retirement_reason

        if not self.dispatch_permitted:
            storage_error = error or NormalizedError(
                Domain.LOCAL_RESOURCE,
                Category.DOWNLOAD_STORAGE_UNAVAILABLE,
                Stage.EXECUTION,
                retryability=Retryability.AFTER_RESOURCE_CHANGE,
                origin=Origin.LOCAL_SYSTEM,
            )
            step = await self._decision_step(
                claim,
                current,
                storage_error,
                observed=observed if factual_terminal_error else None,
                count_failure=factual_terminal_error and self._counts_recovery_failure(storage_error, observed=observed),
                force_storage_not_ready=True,
                outcome="storage_wait",
                retirement_reason=retirement_reason,
            )
            return current, storage_error, observed, step, retirement_reason

        if current.execution is not None and executor is None:
            wait_error = error or self._executor_wait_error(current.execution.executor_id)
            step = await self._decision_step(
                claim,
                current,
                wait_error,
                count_failure=False,
                force_executor_not_ready=True,
                outcome="executor_wait",
                retirement_reason=retirement_reason,
            )
            return current, wait_error, observed, step, retirement_reason

        if current.execution is not None and observed is not None:
            if observed.state == ExecutionState.UNKNOWN:
                step = await self._decision_step(
                    claim,
                    current,
                    error,
                    observed=observed,
                    count_failure=False,
                    outcome="executor_truth_unknown",
                    retirement_reason=retirement_reason,
                )
                return current, error, observed, step, retirement_reason
            if observed.resumable:
                observed = await self._converge_execution(current, executor, observed)
                await self.repository.clear_recovery_quiescence(claim)
                return current, error, observed, _Step(
                    True, True, RecoveryAction.RECONCILE.value,
                    "existing_execution_resumable", "existing_execution_reused",
                ), retirement_reason

        # Top-level adjustment: an executor-cancelled observation reaching
        # here with no other error is treated as an orphaned resource, not a
        # silent no-op reconciliation.
        if observed is not None and observed.state == ExecutionState.CANCELLED and error is None:
            error = self._orphaned_error(observed.handle.executor_id)
        return current, error, observed, None, retirement_reason

    # ------------------------------------------------------------------
    # Recovery decision application
    # ------------------------------------------------------------------

    async def _apply_recovery_decision(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        error: NormalizedError,
        decision,
        *,
        decision_id: str,
        next_index: int | None,
    ) -> bool:
        current = await self._current_artifact(artifact.transfer_id, artifact.id)
        if current is None:
            return False

        if (
            current.execution is not None
            and current.state == "unknown"
            and decision.action in {RecoveryAction.RECONCILE, RecoveryAction.BACKOFF}
        ):
            retry_at = decision.retry_at if decision.retry_at is not None else self.clock()
            reason = decision.quiescence_reason or "retry_backoff"
            wake = decision.wake_condition or f"retry_at:{retry_at}"
            return await self.repository.record_recovery_quiescence(
                claim,
                reason=reason,
                wake_condition=wake,
                blocked_retry_at=retry_at,
            )

        if decision.action == RecoveryAction.FAIL_PERMANENTLY:
            return await self.repository.transition_recovery(
                current.id, "error", error=error, retry_at=0, clear_quiescence=True,
            )

        if decision.action == RecoveryAction.WAIT_FOR_PROVIDER and decision.quiescence_reason == "provider_quota":
            # A quota hold on every usable source: parked on the hold itself
            # (``_wake_quiescent_artifacts`` reads it), not on a timer -- it
            # wakes when the hold lets it ask, or when a source outside the
            # hold arrives.
            return await self._park_existing_execution(
                claim, current, reason="provider_quota", wake=decision.wake_condition or "quota_requalify",
            )

        if decision.action == RecoveryAction.WAIT_FOR_PROVIDER:
            candidate = self._candidate(current)
            provider_id = candidate.provider_id if candidate else ""
            return await self._park_existing_execution(
                claim,
                current,
                reason="provider_disabled",
                wake=f"provider_enabled:{provider_id}" if provider_id else "provider_enabled",
                retry_at=current.retry_at,
            )

        if decision.action == RecoveryAction.WAIT_FOR_RESOURCE:
            reason = decision.quiescence_reason or "executor_unavailable"
            wake = decision.wake_condition or (
                "executor_available"
                if reason == "executor_unavailable"
                else "storage_healthy:local_resource"
            )
            return await self._park_existing_execution(
                claim, current, reason=reason, wake=wake, retry_at=current.retry_at,
            )

        if decision.action == RecoveryAction.WAIT_FOR_OPERATOR:
            return await self._park_existing_execution(
                claim,
                current,
                reason=decision.quiescence_reason or "recovery_exhausted",
                wake=decision.wake_condition or "operator_retry",
                retry_at=current.retry_at,
            )

        if decision.action in {RecoveryAction.RECONCILE, RecoveryAction.BACKOFF}:
            retry_at = decision.retry_at if decision.retry_at is not None else self.clock()
            return await self.repository.transition_recovery(
                current.id,
                "recovery_wait" if retry_at > self.clock() else "queued",
                error=error,
                retry_at=retry_at,
                quiescence_reason=(decision.quiescence_reason or "retry_backoff")
                if retry_at > self.clock() else None,
                wake_condition=(decision.wake_condition or f"retry_at:{retry_at}")
                if retry_at > self.clock() else None,
                clear_quiescence=retry_at <= self.clock(),
            )

        if decision.action == RecoveryAction.REFRESH_CANDIDATE:
            if not await self.repository.reserve_recovery_refresh(
                claim,
                decision_id,
                limit=max(1, self.policy.refreshes_per_recovery_epoch),
                spends_budget=decision.spends_refresh_budget,
            ):
                if next_index is not None:
                    return await self._apply_recovery_decision(
                        claim,
                        current,
                        error,
                        replace(decision, action=RecoveryAction.TRY_ALTERNATE_CANDIDATE),
                        decision_id=decision_id,
                        next_index=next_index,
                    )
                return await self._park_existing_execution(
                    claim,
                    current,
                    reason="recovery_exhausted",
                    wake="operator_retry",
                )
            return await self.repository.transition_recovery(
                current.id,
                "refresh_pending",
                error=error,
                retry_at=decision.retry_at or self.clock(),
                clear_quiescence=True,
            )

        if decision.action == RecoveryAction.TRY_ALTERNATE_CANDIDATE:
            # next_index is not guaranteed to be > current.selected --
            # _next_alternate_index searches by attempt history, not
            # "selected + 1", so a lower index the operator never tried is a
            # legitimate target. Only bounds and "not the artifact's own
            # current selection" (which activate_candidate itself also
            # refuses) remain invalid here.
            if next_index is None or next_index == current.selected or next_index >= len(current.candidates):
                return await self._park_existing_execution(
                    claim,
                    current,
                    reason="recovery_exhausted",
                    wake="operator_retry",
                )
            # One canonical candidate-activation operation: the SAME mutation
            # an operator-requested switch uses
            # (transfers.convergence_engine.TransferEngine
            # .activate_candidate_command), including the partial-file/resume
            # policy this inline branch previously skipped. ``current``'s own
            # execution here is already confirmed terminal by
            # _reconcile_current before this decision is ever reached, so
            # retirement is a no-op confirmation, not a fresh cancel.
            #
            # This call is already running inside ``claim`` -- the real
            # recovery claim (AUTO_RETRY, EXECUTOR_RECOVERY,
            # PROVIDER_RECOVERY, STARTUP_RECONCILE, USER_RETRY, or RESUME)
            # ``recover_artifact`` acquired for its own genuine trigger. Pass
            # that SAME claim through so this activation is attributed to its
            # real recovery authority in provenance, instead of a second,
            # nested claim or a borrowed USER_CANDIDATE_SWITCH identity that
            # would misrepresent an automatic decision as an operator one.
            result = await activate_candidate(
                self, current, next_index,
                retry_at=decision.retry_at or self.clock(), error=error, claim=claim,
            )
            if not result.committed:
                return await self._park_existing_execution(
                    claim,
                    current,
                    reason="recovery_exhausted",
                    wake="operator_retry",
                )
            return True

        retry_at = decision.retry_at if decision.retry_at is not None else self.clock()
        if retry_at > self.clock():
            return await self.repository.transition_recovery(
                current.id,
                "recovery_wait",
                error=error,
                retry_at=retry_at,
                quiescence_reason=decision.quiescence_reason or "retry_backoff",
                wake_condition=decision.wake_condition or f"retry_at:{retry_at}",
            )
        applied = await self.repository.transition_recovery(
            current.id,
            "queued",
            error=error,
            retry_at=retry_at,
            clear_quiescence=True,
        )
        if applied:
            # A same-candidate retry decided now is dispatched under THIS
            # claim when the executor can carry native state across attempts;
            # otherwise the ordinary scheduler dispatches a fresh start.
            requeued = await self._current_artifact(current.transfer_id, current.id)
            candidate = self._candidate(requeued) if requeued is not None else None
            if (requeued is not None and candidate is not None and requeued.execution is None
                    and await self._native_retry_predecessor(requeued, candidate) is not None):
                await self._dispatch_claimed(claim, requeued)
        return applied

    # ------------------------------------------------------------------
    # Manual retry trigger adaptation
    # ------------------------------------------------------------------

    async def _retry_actionable(self, artifacts) -> bool:
        for artifact in artifacts:
            if artifact.state == "completed":
                continue
            context = await self.repository.recovery_context(artifact.id)
            if artifact.state in {
                "error", "recovery_wait", "lost", "unresolved", "refresh_pending",
            }:
                return True
            if context.get("quiescence_reason") in {
                "recovery_exhausted", "provider_disabled", "executor_unavailable",
                "storage_unavailable", "retry_backoff",
            }:
                return True
        return False

    async def retry(self, transfer_id: int, *, reacquire=False):
        """Operator Retry is a serialized trigger adapter, not a recovery
        algorithm. ``reacquire=True`` (DP 1.0.12 canonical lifecycle/recovery/
        completion rework, CANON-001 closure, Gate 9 revision 6) is a
        DIFFERENT, exceptional lifecycle transition -- the operator's Retry of
        a transfer that is already COMPLETED/DELETED -- not the ordinary
        operator-retry decision below. A later submission of the same object
        never reaches it: that is a new lineage (``repository.admit``). Both
        branches are owned here, by the one canonical semantic owner; see
        ``_reacquire_transfer`` for the reacquisition branch's own claim/
        fencing rationale."""
        if reacquire:
            return await self._reacquire_transfer(transfer_id)

        lock = self._transfer_locks.setdefault(transfer_id, asyncio.Lock())
        async with lock:
            transfer = await self.repository.get(transfer_id)
            if transfer is None:
                raise KeyError(transfer_id)
            if transfer.state == TransferState.CONSOLIDATED:
                return await self._reconsider_unverified_associations(transfer)
            if transfer.state == TransferState.DELETED:
                return False
            # A cancelled transfer is final (1.0.3): its stopped execution's
            # partial material is reclaimed (``_retire_stopped_execution_material``),
            # so nothing may reopen it -- not even a recovery reason it held before
            # the cancel, nor an input or a resource it still awaits -- and Retry
            # refuses by name rather than report a success that changed nothing.
            if transfer.state == TransferState.CANCELLED:
                raise CodedValueError("A cancelled download cannot be retried. Add it again to download it.",
                                      code="transfer.retry_cancelled")
            if await self.challenges.current(transfer_id):
                return False
            if any(
                pending for _resource, _state, pending
                in await self.repository.resources(transfer_id)
            ):
                return False
            artifacts = await self.repository.artifacts(transfer_id)
            if artifacts and not await self._retry_actionable(artifacts):
                # Nothing to reacquire: Retry re-runs post-processing alone,
                # without a lifecycle transition to bind the reset to.
                return await self.repository.reset_postprocessing(transfer_id)

            # The post-processing reset is part of this transition (one
            # transaction): a lost epoch or live post-processing changes
            # nothing, never leaving the transfer stripped of its attempts.
            if not await self.repository.state(
                transfer_id,
                TransferState.QUEUED,
                operator=True,
                expected_epoch=transfer.epoch,
                reset_postprocessing=True,
            ):
                return False

            ok = True
            for artifact in artifacts:
                if artifact.state == "completed":
                    continue
                applied = await self.recover_artifact(
                    artifact,
                    trigger=RecoveryTrigger.USER_RETRY,
                )
                if not applied:
                    current = next(
                        (
                            item for item in await self.repository.artifacts(transfer_id)
                            if item.id == artifact.id
                        ),
                        None,
                    )
                    # A concurrent canonical owner may have made the work
                    # productive while this operator request lost/coalesced its
                    # claim. Treat that as success without reapplying authority.
                    if current is None or await self._retry_actionable((current,)):
                        ok = False
            await self.repository.retry_requests(transfer_id, reset_budget=True)
            if artifacts:
                await self._aggregate(transfer_id)
        # Requests were durably requeued, and the transfer lock -- which a
        # running resolution cycle will not admit this transfer past -- is
        # released: the scheduler reconsiders the transfer now. Every earlier
        # return changed no resolution eligibility and wakes nothing.
        self._resolution_opportunity(transfer_id)
        return ok

    async def _reconsider_unverified_associations(self, transfer) -> bool:
        """DP 1.0.12 consolidation corrective, Round 3: the operator-retry
        branch for a transfer that settled CONSOLIDATED while holding at least
        one terminal UNVERIFIED association.

        Remediation 4 made UNVERIFIED terminal for ORDINARY SCHEDULING -- no
        writer, no failover membership, parent may settle -- but never a
        permanent proof lockout: explicit operator reconsideration was always
        part of the contract (only AUTOMATIC/background reconsideration is
        deferred). Once the parent settled, every path back to the ordinary
        equivalence machinery was closed (``TransferRepository.active()``,
        ``_live()``, ``CanonicalOwnership.attach()``'s incoming guard and this
        method's own former blanket refusal), so an operator-reopened request
        could never address the canonical artifact it was already associated
        with.

        Rather than punching an exception into each of those owners -- which
        would also strand a source that turns out to be genuinely DISTINCT,
        since materializing it needs a live parent -- this returns the
        transfer to the ordinary lifecycle exactly once, through the SAME
        epoch-fenced canonical transition owner ``_reacquire_transfer`` uses
        for its own (equally exceptional) terminal reopening. Everything
        afterwards is unchanged, unexceptional machinery: the scheduler sees
        the transfer again, ``coordinate_collection`` re-runs ordinary proof,
        and settlement is re-established by the existing
        ``_finalize_transfer``/aggregation owners -- back to CONSOLIDATED once
        the reconsidered leaf attaches or settles UNVERIFIED again, or by
        ordinary completion if it proves distinct and materializes.

        Settled transfers are NOT broadly reopened: an ordinary consolidated
        transfer holds no such association, is refused here before any
        transition is attempted, and keeps the previous behaviour exactly.
        Nothing autonomous can reach this -- only the operator action can.
        """
        if not await unverified_association_count(transfer.id):
            return False
        if await self.challenges.current(transfer.id):
            return False
        if not await reopen_unverified_associations(transfer.id):
            return False
        if not await self.repository.state(
            transfer.id, TransferState.QUEUED, operator=True, expected_epoch=transfer.epoch,
        ):
            return False
        # The requests are durably reopened and the transfer is live again:
        # wake resolution exactly as the ordinary operator-retry path does.
        self._resolution_opportunity(transfer.id)
        return True

    async def _reacquire_transfer(self, transfer_id: int) -> bool:
        """Resume tracking a transfer the operator retried while it was
        durably COMPLETED or DELETED (DP 1.0.12 canonical lifecycle/recovery/
        completion rework, CANON-001 closure, Gate 9 revision 7: moved here
        from ``_engine_base.TransferEngine``, the sole remaining lower-layer
        semantic method; an exceptional lifecycle transition like any other,
        not a neutral primitive. DP 1.0.13: ``submit()`` no longer reaches it
        -- a later submission of the same object is a new lineage).

        Precondition is authoritative here, not merely assumed from the
        caller: only a transfer CURRENTLY COMPLETED or DELETED is eligible
        (rev. 6 checked only for CONSOLIDATED, which under-enforced this).

        Concurrency (Gate 9 rev. 8 correction -- rev. 7 fenced the MUTATING
        native calls per-attempt but still performed the initial native
        executor observation in the plan-building loop before acquiring
        EITHER ``_execution_cycle_lock`` or the per-attempt
        ``_convergence_lock``; a review correctly found this left a real
        unfenced-observe window a concurrent ``pause()``/``resume()`` could
        race via its own, separately-fenced ``_converge_execution()`` call
        on the SAME handle). Only genuinely static, non-native facts --
        which artifact ids exist for this transfer -- are gathered before
        the critical section now; NO native call happens there. Once inside
        ``self._execution_cycle_lock`` (the SAME lock ``reconcile_executions()``
        holds for its own whole cycle, closing the "scheduler observes/
        mutates artifacts this method is still rewriting" race exactly as
        before) and, per artifact, its own ``self._convergence_lock(handle
        .attempt_id)`` (the SAME per-attempt lock ``_converge_execution``
        uses for every native pause/resume/cancel), this method re-reads the
        artifact fresh and performs its OWN executor observation for the
        first time -- there is no unfenced observation left to carry across
        the boundary, because none is taken before it. A concurrent
        ``pause()``/``resume()`` racing this exact handle therefore cannot
        interleave with this method's observe/cancel/persist sequence for
        it at any point: whichever side wins the per-attempt lock completes
        first, and the other safely detects the ownership/handle mismatch
        via ``_converge_execution``'s own existing check rather than
        double-mutating or racing a native call. Operator-initiated
        ``retry()`` on this SAME transfer id cannot race this method at all
        -- both are branches of one ``retry()`` call serialized by the SAME
        ``self._transfer_locks`` entry acquired below. The only race this
        method's own lock protects directly is therefore what remains
        genuine: two concurrent operator reacquisitions racing to reacquire
        the SAME terminal transfer.

        This method no longer clears durable pause intent at the end (Gate 9
        revision 9 correction). It used to call ``pause_intent(transfer_id,
        False)`` unconditionally after the mutation loop, on the assumption
        a reacquired transfer should simply start unpaused. That assumption
        was already false in the ordinary case -- terminal settlement
        (``_retire_transfer_auxiliary_state_in_db``, run when the transfer
        first became COMPLETED/DELETED/CANCELLED/CONSOLIDATED) already
        DELETES the ``transfer_pause_intents`` row entirely, so there is
        normally nothing left to clear by the time this method runs. The
        only case where the call had any effect at all was a concurrent
        operator ``pause()`` landing mid-reacquisition: ``pause()`` sets the
        intent row immediately (``set_pause_and_fence``, unguarded by any
        lock this method holds) before it ever reaches the per-attempt
        ``_convergence_lock`` this method also holds for that same artifact
        -- so the unconditional clear, running after this method releases
        that lock, could silently overwrite a genuine, newer user pause
        request with a stale ``False``. ``pause_intent`` is a plain upsert
        with no generation/CAS of its own, so there was nothing to detect
        the conflict. Simply removing the call (rather than reintroducing it
        behind a canonical claim/fence) is correct precisely because it was
        never doing anything useful in the case it was meant to handle.
        """
        lock = self._transfer_locks.setdefault(transfer_id, asyncio.Lock())
        async with lock:
            transfer = await self.repository.get(transfer_id)
            if transfer is None:
                raise KeyError(transfer_id)
            if transfer.state not in {TransferState.COMPLETED, TransferState.DELETED}:
                return False
            if await self.challenges.current(transfer_id):
                return False
            if any(pending for _resource, _state, pending in await self.repository.resources(transfer_id)):
                return False
            artifact_ids = [artifact.id for artifact in await self.repository.artifacts(transfer_id)]
            async with self._execution_cycle_lock:
                # Reopening delivered work re-runs its post-processing: the
                # reset (attempts, extraction status and error) commits with
                # this transition or not at all.
                if not await self.repository.state(transfer_id, TransferState.ACCEPTED,
                                                   operator=True, expected_epoch=transfer.epoch,
                                                   reset_postprocessing=True):
                    return False
                # The semantic point that knows terminal work was reopened for
                # reacquisition; its generation owner records that durably.
                await self.repository.record_terminal_reacquisition(transfer_id, self.clock())
                for artifact_id in artifact_ids:
                    artifact = await self._current_artifact(transfer_id, artifact_id)
                    if artifact is None:
                        return False
                    handle = artifact.execution
                    handle_lock = self._convergence_lock(handle.attempt_id) if handle else contextlib.nullcontext()
                    async with handle_lock:
                        if handle is not None:
                            current = await self._current_artifact(transfer_id, artifact_id)
                            if (current is None or current.execution is None
                                    or current.execution.attempt_id != handle.attempt_id):
                                return False
                            artifact = current
                        candidate = artifact.candidates[artifact.selected] if artifact.candidates else None
                        executor = self.registry.executor_for_handle(artifact.execution) if artifact.execution else None
                        if executor is None and artifact.execution is not None:
                            return False
                        observation = None
                        if executor is not None and artifact.execution:
                            observation = await self._observe_execution(executor, artifact.execution)
                            if observation.state == ExecutionState.UNKNOWN:
                                return False
                            artifact = replace(artifact, execution=observation.handle)
                        if observation:
                            if observation.resumable:
                                await self.repository.execution(observation)
                                continue
                        if candidate is None:
                            if artifact.execution and not await self._stop_confirmed(executor, artifact.execution):
                                return False
                            await self.repository.artifact_state(artifact.id, "unresolved", release=True)
                            await self.repository.retry_requests(transfer_id, request_id=artifact.request_id)
                            continue
                        try:
                            executor, work, footprint = self._artifact_work(artifact, executor)
                        except TransferError:
                            return False
                        if await self._possessed(artifact, candidate, work, footprint):
                            await self.repository.artifact_state(artifact.id, "completed")
                            continue
                        if artifact.execution and not await self._stop_confirmed(executor, artifact.execution):
                            return False
                        await self.repository.reset_retry_budget(artifact.id)
                        await self.repository.artifact_state(artifact.id, "unresolved", release=True)
                        origin = await self.canonical.origin_for(artifact, candidate)
                        if origin is not None:
                            record = origin.request
                        else:
                            record = next(item for item in await self.repository.requests(transfer_id) if item.id == artifact.request_id)
                        if not record.parent_id or not await self._renew_source_parent(record, operator=True):
                            await self.repository.artifact_state(artifact.id, "queued", release=True)
                # A revived file whose selected source an operator switch
                # replaced (one cancelled before the switch landed, which the
                # landing left as it was) is held for that landing; its root
                # already resolved, so nothing else would land it. Reopening
                # that root resolves it again on its current route and the
                # landing takes the replaced candidate's place -- never the
                # superseded provider, never an indefinite hold. A root owing
                # no landing is not touched.
                for record in await self.repository.requests(transfer_id):
                    if (record.parent_id is None and record.state == "resolved"
                            and await self.repository.route_replacement_pending(record.id)):
                        await self.repository.retry_requests(transfer_id, request_id=record.id, reset_budget=True)
                await self.repository.retry_requests(transfer_id, reset_budget=True)
                return True

    async def _stop_confirmed(self, executor, handle) -> bool:
        """Cancel native work and persist the observed truth; only a
        positively observed stop confirms."""
        stopped = await self._cancel_execution(executor, handle)
        await self.repository.execution(stopped)
        return stopped.stopped

    async def _renew_source_parent(self, record, *, operator=False):
        """Re-observe a manifest-member request's parent resource and renew
        it when durably expired/absent (moved here from
        ``_engine_base.TransferEngine`` alongside ``_reacquire_transfer``,
        its only caller -- DP 1.0.12 canonical lifecycle/recovery/completion
        rework, CANON-001 closure, Gate 9 revision 6)."""
        parent = next((item for item in await self.repository.requests(record.transfer_id) if item.id == record.parent_id), None)
        if parent is None or parent.resource is None:
            return False
        provider = self.registry.providers.get(parent.resource.provider_id)
        if not isinstance(provider, ResourceLookup):
            return False
        try:
            observation = await provider.observe(parent.resource)
        except Exception as exc:
            error = exc.error if isinstance(exc, TransferError) else unknown_failure(exc,
                integration_id=provider.descriptor.id, domain=Domain.PROVIDER, stage=Stage.RECONCILIATION)
            await self.repository.outcome(record.transfer_id, TransferOutcome(OutcomeKind.FAILURE, error))
            return False
        await self.repository.resource_observation(record.transfer_id, observation.resource, observation.state)
        if observation.state not in {ResourceState.ABSENT, ResourceState.EXPIRED}:
            return False
        error = self._error(Category.RESOURCE_EXPIRED, Stage.RESOLUTION, domain=Domain.PROVIDER,
            retryability=Retryability.AFTER_RERESOLUTION)
        decision = self.policy.retry_resolution(error, 0 if operator else parent.attempts, self.clock())
        if not decision.automatic:
            return False
        if observation.state != ResourceState.ABSENT and parent.resource.ownership in {Ownership.CREATED, Ownership.ADOPTED}:
            await self.repository.cleanup_intent(parent.transfer_id, parent.resource.id, CleanupAuthority.OWNED)
            await self._cleanup_pending()
            if any(resource.id == parent.resource.id and pending for resource, _state, pending in await self.repository.resources(record.transfer_id)):
                return False
        await self.repository.renew_parent(parent, self.clock() if operator else decision.retry_at, reset_budget=operator)
        return True

    # ------------------------------------------------------------------
    # Recovery entry point
    # ------------------------------------------------------------------

    async def _run_claimed_recovery(
        self,
        claim: RecoveryClaim,
        artifact: Artifact,
        trigger: RecoveryTrigger,
        error: NormalizedError | None,
        observed: ExecutionObservation | None,
        *,
        refused_candidate: str | None = None,
    ) -> _Step:
        current, error, observed, handled, retirement = await self._reconcile_current(
            claim, artifact, trigger, error, observed,
        )
        return handled or await self._plan_after_reconcile(
            claim, current or artifact, trigger, error, observed, retirement,
            refused_candidate=refused_candidate,
        )

    async def recover_artifact(
        self,
        artifact: Artifact | int,
        *,
        trigger: RecoveryTrigger,
        error: NormalizedError | None = None,
        observed: ExecutionObservation | None = None,
        refused_candidate: str | None = None,
    ) -> bool:
        """One durable claim per artifact; same-task nested failure reuses it.

        ``refused_candidate``: ``error`` is a provider's refusal of the fresh
        execution material a dispatch just asked for, for that candidate
        (``_engine_base._dispatch``)."""
        trigger = RecoveryTrigger(trigger)
        artifact = await self._artifact_ref(artifact)
        if artifact is None:
            return False
        task = asyncio.current_task()
        claims, nested_steps = self._claim_maps()
        key = (task, artifact.id)
        existing = claims.get(key)
        if existing is not None:
            if not await self.repository.recovery_claim_current(existing, now=self.clock()):
                return False
            step = await self._run_claimed_recovery(
                existing, artifact, trigger, error, observed, refused_candidate=refused_candidate,
            )
            nested_steps[key] = step
            return step.applied

        claim = await self.repository.claim_recovery(
            artifact.id,
            trigger,
            self.clock(),
            lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
        )
        if claim is None:
            return False
        claims[key] = claim
        step = _Step(False, False, RecoveryAction.RECONCILE.value,
                     "reconciled_current_state", "coalesced")
        try:
            step = await self._run_claimed_recovery(
                claim, artifact, trigger, error, observed, refused_candidate=refused_candidate,
            )
            nested = nested_steps.pop(key, None)
            if nested is not None:
                step = nested
            return step.applied
        except Exception as exc:
            step = _Step(
                True, False, RecoveryAction.RECONCILE.value,
                f"recovery_application_error:{type(exc).__name__}", "application_error",
            )
            return False
        finally:
            claims.pop(key, None)
            nested_steps.pop(key, None)
            if await self.repository.recovery_claim_current(claim):
                await self.repository.record_phase3_application(
                    claim,
                    action=step.action,
                    reason=step.reason,
                    reconstruction_reason=step.reconstruction_reason,
                    retirement_reason=step.retirement_reason,
                    partial_preserved=True,
                )
                await self._finish_claim(
                    claim,
                    action=step.action,
                    reason=step.reason,
                    outcome=step.outcome,
                    artifact=artifact,
                    candidate_changed=step.candidate_changed,
                    reconstruction_reason=step.reconstruction_reason,
                    retirement_reason=step.retirement_reason,
                )

    async def _recover_artifact(self, artifact: Artifact, error: NormalizedError):
        return await self.recover_artifact(
            artifact,
            trigger=RecoveryTrigger.AUTO_RETRY,
            error=self.policy.compatibility(error),
        )

    async def _schedule_refresh(self, artifact: Artifact, error: NormalizedError, *,
                                refused_candidate: str | None = None):
        return await self.recover_artifact(
            artifact,
            trigger=RecoveryTrigger.AUTO_RETRY,
            error=self.policy.compatibility(error),
            refused_candidate=refused_candidate,
        )

    async def _refresh(self, artifact: Artifact):
        return await self.recover_artifact(artifact, trigger=RecoveryTrigger.AUTO_RETRY)

    # ------------------------------------------------------------------
    # Manual candidate activation (operator path; shares the same claim
    # system and mutation as the automatic TRY_ALTERNATE_CANDIDATE decision)
    # ------------------------------------------------------------------

    async def activate_candidate_command(
        self, transfer_id: int, artifact_id: int, target_index: int, *, permit_discard: bool = True,
        expected_demand=None, fulfils_choice: str | None = None, target_candidate_id: str | None = None,
    ) -> ActivationResult | None:
        """Operator-requested candidate activation entry point: the manual
        counterpart to ``recover_artifact``, fenced by the SAME exclusive
        claim system (``claim_recovery`` is exclusive across every trigger,
        this one included) so a concurrent AUTO_RETRY/USER_RETRY/RESUME/
        scheduler recovery observation can never interleave with this
        mutation, and a stale claim from either side can never overwrite the
        other's outcome. Returns ``None`` only when the claim itself could
        not be acquired (a concurrent recovery trigger currently owns the
        artifact); every other outcome -- including a validation failure --
        is a real ``ActivationResult`` with ``committed=False``, never an
        exception.

        The mutation itself (transfers.candidate_activation.activate_candidate)
        is the SAME one the automatic TRY_ALTERNATE_CANDIDATE decision uses
        (this class's own ``_apply_recovery_decision``); this method supplies
        claim acquisition and completion, not a second implementation of the
        switch itself.
        """
        # The landing of an operator's pending provider choice is that
        # operator's route switch reaching the file (transfers.provider_choice).
        trigger = (RecoveryTrigger.USER_ROUTE_SWITCH if fulfils_choice is not None
                   else RecoveryTrigger.USER_CANDIDATE_SWITCH)
        claim = await self.repository.claim_recovery(
            artifact_id, trigger, self.clock(),
            lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
            expected_demand=expected_demand,
        )
        if claim is None:
            return None
        result = None
        try:
            artifact = await self._current_artifact(transfer_id, artifact_id)
            if artifact is None:
                result = ActivationResult(False, "not_found", transfer_id=transfer_id, artifact_id=artifact_id)
                return result
            if target_candidate_id is not None:
                # The target is named by IDENTITY: re-found on the artifact read
                # under this claim, never trusted to still sit at an index the
                # caller computed before the claim.
                target_index = next((index for index, item in enumerate(artifact.candidates)
                                     if str(item.id) == str(target_candidate_id)), None)
                if target_index is None:
                    result = ActivationResult(False, "target_moved", transfer_id=transfer_id, artifact_id=artifact_id)
                    return result
            result = await activate_candidate(self, artifact, target_index, retry_at=0, claim=claim,
                                              permit_discard=permit_discard, fulfils_choice=fulfils_choice)
            return result
        finally:
            outcome = result.reason if result is not None else "application_error"
            await self._finish_claim(
                claim,
                action=trigger.value,
                reason=outcome,
                outcome="activated" if (result is not None and result.committed) else "not_applied",
                artifact=await self._current_artifact(transfer_id, artifact_id),
                candidate_changed=bool(result is not None and result.committed),
                retirement_reason=result.retirement if result is not None else None,
            )

    async def claim_route_switch(self, artifact_ids) -> tuple[RecoveryClaim, ...] | None:
        """An operator's provider switch of ONE root of a transfer that is not
        one torrent root (``transfers.manual_route_switch``) is fenced by the
        SAME exclusive claim system as every other trigger: a
        ``USER_ROUTE_SWITCH`` claim on every artifact whose selected candidate
        that root alone produced -- all of them, or none. When any is held by
        another trigger, the claims already taken are finished unapplied and
        ``None`` says so; nothing else changed."""
        claims: list[RecoveryClaim] = []
        for artifact_id in artifact_ids:
            claim = await self.repository.claim_recovery(
                int(artifact_id), RecoveryTrigger.USER_ROUTE_SWITCH, self.clock(),
                lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
            )
            if claim is None:
                for taken in claims:
                    await self._finish_claim(taken, action=RecoveryTrigger.USER_ROUTE_SWITCH.value,
                                             reason="claim_unavailable", outcome="not_applied")
                return None
            claims.append(claim)
        return tuple(claims)

    async def _complete_source_transition(self, artifact: Artifact, observed: ExecutionObservation):
        """Resume is the commit point of a paused source switch
        (``TransferRepository.select_desired_source``), reached only from the
        canonical lifecycle owner's resume (``_converge_execution``).

        Under a RESUME recovery claim the parked writer is retired and a fresh
        writer for the selected candidate admitted through the one candidate
        activation, with ``permit_discard=False``: a switch the operator made
        without any discard never discards at Resume. When the selected
        candidate's continuation plan would discard (or the switch cannot
        otherwise be applied) the desired selection is withdrawn, the operator
        is told, and the parked writer continues on its own source; a
        transient refusal (a newer claim or intent) leaves it for the next
        Resume convergence."""
        claim = await self.repository.claim_recovery(
            artifact.id, RecoveryTrigger.RESUME, self.clock(),
            lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
        )
        if claim is None:
            return observed
        result = None
        try:
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            pending = (await self.pending_source(current)
                       if current is not None and current.execution == artifact.execution else None)
            if pending is None:
                return observed
            writer_candidate, selected = pending
            writer_index = resolve_candidate_index(current, writer_candidate)
            desired = current.candidates[selected]
            if writer_index is not None:
                result = await activate_candidate(self, replace(current, selected=writer_index), selected,
                                                  retry_at=0, claim=claim, permit_discard=False)
                if result.committed or result.reason in _TRANSIENT_HANDOFF_REFUSALS:
                    return observed
            if writer_index is not None:
                await self.repository.select_desired_source(
                    current.id, current.execution, writer_index, claim=claim,
                    activation_provenance=self.repository.build_candidate_activation_detail(
                        transfer_id=current.transfer_id, artifact_id=current.id, old_candidate=desired,
                        new_candidate=writer_candidate, authority=claim.trigger.value,
                        recovery_generation=claim.generation, old_execution_id=current.execution.attempt_id,
                        partial_decision="reused", admission_decision="source_transition_withdrawn",
                        outcome="withdrawn"),
                    transition={"transition": "withdrawn", "from_candidate_id": str(writer_candidate.id),
                                "to_candidate_id": str(desired.id),
                                "reason": result.reason if result is not None else "writer_candidate_unavailable"})
                await self.repository.record_manual_candidate_failover(
                    transfer_id=current.transfer_id, artifact_id=current.id, filename=current.name,
                    requested_candidate_id=str(desired.id), previous_candidate=writer_candidate,
                    selected_candidate=desired, source_host="", outcome="failure", execution_transition="unchanged",
                    error=NormalizedError(Domain.LIFECYCLE, Category.RESOURCE_STATE_CONFLICT, Stage.RECONCILIATION,
                                          retryability=Retryability.NEVER, operator_action_required=True))
            return observed
        finally:
            await self._finish_claim(
                claim, action="source_transition",
                reason=result.reason if result is not None else "source_transition_withdrawn",
                outcome="activated" if (result is not None and result.committed) else "not_applied",
                artifact=await self._current_artifact(artifact.transfer_id, artifact.id),
                candidate_changed=bool(result is not None and result.committed),
                retirement_reason=result.retirement if result is not None else None,
            )

    async def converge_collection_member(self, inversion, target: str) -> bool:
        """Hand one inverted collection member to its collection owner
        (``transfers.cohorts.converge_collection_ownership`` names the
        inversion and the owner member's ``target``).

        The later canonical is taken under a COLLECTION_CONVERGENCE recovery
        claim -- the same exclusive fence every recovery trigger and operator
        candidate switch uses -- so nothing else can mutate or re-dispatch it
        meanwhile. Any writer it has is retired through the one shared writer-
        retirement and partial-file policy (``candidate_activation
        .retire_writer``), with the owner's artifact at ``target`` as the
        replacement: partial bytes survive only where that policy already
        allows it. Only a confirmed-terminal writer lets the ownership
        transaction (``CanonicalOwnership.converge``) run, fenced by the same
        claim; after it the owner's artifact is ordinary queued work that
        dispatches normally. A claim held elsewhere, an uncertain retirement or
        a changed state leaves ownership untouched, and the next decision tries
        again. A writer that already succeeded is not retired."""
        claim = await self.repository.claim_recovery(
            inversion.canonical.id, RecoveryTrigger.COLLECTION_CONVERGENCE, self.clock(),
            lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
        )
        if claim is None:
            return False
        current = None
        reason, retirement, converged = "artifact_disappeared", None, False
        try:
            current = await self._current_artifact(inversion.canonical.transfer_id, inversion.canonical.id)
            if current is None:
                return False
            retired = await retire_writer(
                self, current, self._candidate(current), replace(current, target=target), inversion.candidates[0],
                boundary=RecoveryTrigger.COLLECTION_CONVERGENCE.value,
            )
            retirement = retired.retirement
            if retired.reason:
                reason = retired.reason
                return False
            converged = await self.canonical.converge(inversion, target, claim=claim, now=self.clock())
            reason = "converged" if converged else "commit_conflict"
            return converged
        finally:
            await self._finish_claim(
                claim, action="collection_convergence", reason=reason,
                outcome="converged" if converged else "not_applied", artifact=current,
                retirement_reason=retirement,
            )

    # ------------------------------------------------------------------
    # Dispatch readiness routing
    # ------------------------------------------------------------------

    async def _dispatch(self, artifact: Artifact, *, reason: str = "admission"):
        """Route pre-execution readiness failures through canonical recovery."""
        candidate = self._candidate(artifact)
        readiness = self._dispatch_readiness(candidate) if candidate is not None else None
        if readiness == "provider":
            return await self.recover_artifact(
                artifact,
                trigger=RecoveryTrigger.AUTO_RETRY,
                error=self._provider_wait_error(candidate),
            )
        if readiness == "executor":
            return await self.recover_artifact(
                artifact,
                trigger=RecoveryTrigger.AUTO_RETRY,
                error=self._executor_wait_error(),
            )
        if readiness == "expired":
            error = NormalizedError(
                Domain.RESOLUTION,
                Category.CANDIDATE_EXPIRED,
                Stage.CANDIDATE_PREPARATION,
                retryability=Retryability.AFTER_RERESOLUTION,
                origin=Origin.CORE,
                integration_id=candidate.provider_id,
            )
            return await self.recover_artifact(
                artifact,
                trigger=RecoveryTrigger.AUTO_RETRY,
                error=error,
            )
        if candidate is not None and await self._quota_held(artifact, candidate, reserve=True):
            # The provider is not asked while the source's quota scope is held
            # (or another file holds its requalification turn): recovery goes
            # on through another source, or waits for the requalification.
            return await self.recover_artifact(
                artifact,
                trigger=RecoveryTrigger.AUTO_RETRY,
                error=self._provider_wait_error(candidate),
            )
        return await super()._dispatch(artifact, reason=reason)

    # ------------------------------------------------------------------
    # Automatic recovery adapters / wake / startup / pause-resume
    # ------------------------------------------------------------------

    async def _wake_quiescent_recoveries(self) -> RecoveryWakeReport:
        """Ask the canonical recovery owner to make whatever progress is
        currently legal, for every quiesced artifact of every non-terminal
        transfer, and REPORT what it actually did.

        The wake decision below is unchanged: every policy that parks an
        artifact still parks it here -- pause intent, INPUT_REQUIRED, recovery
        exhaustion, retry backoff that is not yet due, storage admission,
        materialization authority, provider/executor availability. Nothing is
        forced, no trigger is upgraded, and no claim is manufactured; the only
        thing added is a count of the recoveries ``recover_artifact`` reports
        it APPLIED, so an operator-triggered broad recovery pass can state a
        real canonical outcome instead of an inventory size.

        ``recover_artifact`` already contains its own application failures and
        answers False for them. What escapes it is a failure of this pass --
        reading the artifact set, or the claim system itself -- and that is
        recorded as a neutral error against the artifact it happened on rather
        than abandoning the remaining work.
        """
        considered = applied = 0
        errors: list[NormalizedError] = []

        async def wake(artifact, *, trigger) -> None:
            nonlocal considered, applied
            considered += 1
            try:
                if await self.recover_artifact(artifact, trigger=trigger):
                    applied += 1
            except Exception as exc:
                errors.append(exc.error if isinstance(exc, TransferError) else unknown_failure(
                    exc, integration_id="", domain=Domain.RECONCILIATION, stage=Stage.RECONCILIATION))

        await self._wake_quiescent_artifacts(wake)
        return RecoveryWakeReport(considered, applied, tuple(errors))

    async def _wake_quiescent_artifacts(self, wake):
        for transfer in await self.repository.active():
            for artifact in await self.repository.artifacts(transfer.id):
                context = await self.repository.recovery_context(artifact.id)
                reason = context.get("quiescence_reason")
                if not reason:
                    continue
                if transfer.paused or reason in {"input_required", "recovery_exhausted"}:
                    continue
                candidate = self._candidate(artifact)
                provider_ready = self._candidate_provider_enabled(candidate)
                if candidate is not None and not provider_ready:
                    if reason != "provider_disabled":
                        await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)
                    continue
                if reason == "provider_disabled":
                    await wake(artifact, trigger=RecoveryTrigger.PROVIDER_RECOVERY)
                elif reason == "executor_unavailable":
                    if (
                        artifact.execution is not None
                        and self.registry.executor_for_handle(artifact.execution) is not None
                    ) or (
                        artifact.execution is None
                        and candidate is not None
                        and self.registry.claimants(ExecutionSubject.of(candidate))
                    ):
                        await wake(artifact, trigger=RecoveryTrigger.EXECUTOR_RECOVERY)
                elif reason == "storage_unavailable" and self.dispatch_permitted:
                    await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)
                elif context.get("wake_condition") == SOURCE_ATTACHED_WAKE:
                    # A source joined after exhaustion. While only a provider
                    # quota hold keeps it from being tried, the file waits.
                    if (await self._next_alternate_index(artifact) is not None
                            or await self._next_alternate_index(artifact, include_quota_held=True) is None):
                        await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)
                elif reason == "retry_backoff" and artifact.retry_at <= self.clock():
                    await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)
                elif reason == "provider_quota" and (
                        await self._quota_held_until(artifact, candidate) is None
                        or await self._next_alternate_index(artifact) is not None):
                    # The hold now lets it ask (requalification due and no
                    # other file holding the one turn, or the hold cleared),
                    # or a source outside the hold arrived: recovery decides.
                    await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)
                elif reason == "materialization_hold":
                    # Gate 9 revision-6 rejection finding 1: HOLD parking
                    # (``_reconcile_unauthorized_existing_execution`` /
                    # ``_park_existing_execution``) leaves the artifact
                    # quiesced as ``recovery_wait`` with
                    # ``quiescence_reason="materialization_hold"`` -- the
                    # base execution loop only reprocesses existing
                    # executions in queued/downloading/unknown/verifying/
                    # paused, so without this branch a HOLD-parked writer
                    # would stay parked indefinitely once authorization
                    # became PROCEED again. Re-derive readiness from the SAME
                    # admission authority that parked it (never a cached/
                    # forced value) and, once it reports PROCEED, route
                    # through the ordinary recovery-trigger adapter: a
                    # paused, resumable execution is resumed by the existing
                    # admission-gated ``_converge_execution`` PAUSED branch,
                    # never a fresh dispatch -- no user Retry, no manually
                    # acquired claim.
                    admission = await self.repository.materialization_authorization(artifact)
                    if admission.kind == MaterializationAdmissionKind.PROCEED:
                        await wake(artifact, trigger=RecoveryTrigger.AUTO_RETRY)

    async def reconcile_executions(self):
        startup = set(getattr(self, "_startup_recovery_artifacts", set()))
        if startup:
            self._startup_recovery_artifacts = set()
            for transfer in await self.repository.active():
                for artifact in await self.repository.artifacts(transfer.id):
                    if artifact.id in startup:
                        await self.recover_artifact(
                            artifact,
                            trigger=RecoveryTrigger.STARTUP_RECONCILE,
                        )
        # DP 1.0.12 canonical lifecycle/recovery/completion rework (CANON-001
        # closure, Gate 9 revision): this class is now the sole owner of BOTH
        # the wake decision (_wake_quiescent_recoveries) and the scheduling
        # trigger that invokes it every reconcile cycle -- previously invoked
        # via a passthrough wrapper in transfers._engine_recovery.py, which
        # also carried a second, shadowed _wake_quiescent_recoveries
        # implementation of its own.
        report = await self._wake_quiescent_recoveries()
        await super().reconcile_executions()
        # The scheduler ignores this; an operator-triggered broad recovery pass
        # reports it. Either way it is derived from THIS cycle's own canonical
        # outcomes and nothing is retained between cycles.
        return report

    async def _process_executions(
        self,
        transfer_id,
        artifacts,
        observations=None,
        *,
        dispatch_allowed=True,
    ):
        observations = observations or {}
        if not artifacts:
            # Nothing below gates a transfer that holds no artifact, so it
            # reaches the base implementation's one tick-path aggregation like
            # any other: a lineage whose every logical obligation terminally
            # failed before it materialized anything (all of its routes
            # exhausted, a request-global refusal) converges to its terminal
            # state here -- on this cycle, and on the first cycle after a
            # restart -- instead of staying ``pending`` forever.
            await super()._process_executions(transfer_id, (), observations, dispatch_allowed=dispatch_allowed)
            return
        admitted = []
        for artifact in artifacts:
            candidate = self._candidate(artifact)
            # Routing eligibility and already-satisfied delivery truth are
            # SEPARATE facts. Every gate below parks a CONTINUATION -- work
            # this artifact still needs from a provider, an executor or a
            # newer materialization generation. An artifact that is already
            # durably satisfied needs none of them: its logical delivery
            # obligation is discharged, the canonical material exists, and the
            # only thing left is for the parent to be told. Gating it would
            # make an administrative Enable toggle a veto on terminalizing
            # work that is already done -- and, because every gate below
            # ``continue``s, it would also skip the one tick-path call to
            # ``_aggregate`` at the end of the base implementation, which is
            # exactly how a completed artifact left its parent stuck.
            # ``_provider_continuation_required`` is built from the same
            # canonical facts parent aggregation itself votes on; nothing new
            # is invented here. It scopes ONLY the provider gate: the executor
            # and materialization-admission gates below are execution-authority
            # questions, not provider-continuation ones, and a live execution
            # must keep answering them (generation-A/B fencing in particular).
            if artifact.execution is not None:
                if (candidate is not None and _provider_continuation_required(artifact)
                        and not self._candidate_provider_enabled(candidate)):
                    await self.recover_artifact(
                        artifact,
                        trigger=RecoveryTrigger.AUTO_RETRY,
                        error=self._provider_wait_error(candidate),
                    )
                    continue
                if self.registry.executor_for_handle(artifact.execution) is None:
                    await self.recover_artifact(
                        artifact,
                        trigger=RecoveryTrigger.AUTO_RETRY,
                        error=self._executor_wait_error(artifact.execution.executor_id),
                    )
                    continue
                # Universal execution-admission invariant (Workstream A,
                # specification section 7.5) on the ORDINARY scheduler
                # cadence, not only when some other caller happens to route
                # this artifact through an explicit recovery trigger. Without
                # this, a generation-A execution that is merely still
                # transferring (no error, no candidate/executor problem) is
                # never revalidated against a newer materialization
                # generation and can keep writing indefinitely after
                # generation B becomes authoritative.
                # A satisfied artifact is not a candidate for re-admission:
                # its material already exists and the only step left is the
                # parent being told, so it must reach the aggregation at the
                # end of the base implementation rather than being gated here.
                if artifact.state != "completed":
                    admission = await self.repository.materialization_authorization(artifact)
                    if admission.kind != MaterializationAdmissionKind.PROCEED:
                        await self._reconcile_unauthorized_existing_execution(artifact)
                        continue
            admitted.append(artifact)
        # ONE base pass for the transfer this cycle, and with it its one
        # lifecycle aggregation -- also when every artifact was gated above.
        # Handing the base one artifact at a time aggregated the whole
        # transfer once per member: a cycle quadratic in decomposition size,
        # long enough that a writer started in one cycle was first observed
        # (already finished) in the next, so it was never durably running.
        await super()._process_executions(
            transfer_id,
            tuple(admitted),
            observations,
            dispatch_allowed=dispatch_allowed,
        )

    async def _reconcile_unauthorized_existing_execution(self, artifact: Artifact) -> None:
        """Route a HOLD/STALE existing execution discovered on the ordinary
        reconciliation cadence into the same claim-fenced machinery an
        explicit recovery trigger already uses (specification section 7.5).

        STALE is retired through ``_retire_stale_execution`` -- the same
        cancel/confirm/detach primitive ``_dispatch_claimed`` uses -- so a
        stale writer is cancelled and deauthorized without requiring a user
        Retry or any other manually manufactured recovery claim. Retirement
        provenance (``retirement_reason`` / ``outcome="retired"``) is only
        ever recorded when ``_retire_stale_execution`` reports back that
        detach actually happened (Gate 9 revision-5 rejection finding 2); a
        deferred/claim-lost result leaves the association durably intact and
        is reported as such, never as a false "retired".

        HOLD reuses the SAME existing pause/retire machinery
        ``_park_existing_execution`` already applies for every other
        non-error quiescence category (provider-disabled,
        executor-unavailable, storage-unavailable): pause the native writer
        if it is resumable/pausable, or cancel it if it is not -- an already
        active writer must not keep producing unauthorized materialization
        merely because HOLD, unlike STALE, is not itself a retirement
        decision (Gate 9 revision-5 rejection finding 1). Like those other
        quiescence categories, parking consumes no retry budget and records
        no failure/error; the artifact resumes ordinary reconciliation on its
        own the next time admission reports PROCEED.

        A missed claim (another trigger currently owns the artifact) is not
        an error; the very next scheduler tick re-evaluates admission.
        """
        claim = await self.repository.claim_recovery(
            artifact.id,
            RecoveryTrigger.AUTO_RETRY,
            self.clock(),
            lease_seconds=max(300.0, float(self.policy.max_retry_delay)),
        )
        if claim is None:
            return
        action, reason, retirement_reason = RecoveryAction.RECONCILE.value, "materialization_hold", None
        try:
            current = await self._current_artifact(artifact.transfer_id, artifact.id)
            if current is None or current.execution is None:
                return
            # Revalidate under the claim immediately before acting (closes
            # the TOCTOU window between the pre-claim read and claim
            # acquisition -- specification section 7.4).
            admission = await self.repository.materialization_authorization(current)
            if admission.kind == MaterializationAdmissionKind.STALE:
                result = await self._retire_stale_execution(claim, current)
                if result == self._RETIRED:
                    reason, retirement_reason = "materialization_stale", "materialization_superseded"
                else:
                    reason = f"materialization_stale_{result}"
            elif admission.kind == MaterializationAdmissionKind.HOLD:
                await self._park_existing_execution(
                    claim, current, reason="materialization_hold", wake="materialization_authorized",
                )
                reason = "materialization_hold"
        finally:
            if await self.repository.recovery_claim_current(claim):
                await self.repository.record_phase3_application(
                    claim, action=action, reason=reason,
                    retirement_reason=retirement_reason, partial_preserved=True,
                )
                await self._finish_claim(
                    claim, action=action, reason=reason,
                    outcome="retired" if retirement_reason else "quiesced",
                    artifact=artifact, retirement_reason=retirement_reason,
                )

    async def pause(self, transfer_id: int, *, holder: str | None = None):
        """DownloadPulse Pause: durable pause intent, then every writer of the
        transfer through the one writer retirement (quiesce, forced
        checkpoint, fence). Afterwards no writer may make acquisition
        progress and the artifacts' material is exactly what was committed.
        A native executor pause is only an optional quiesce inside that
        retirement; lacking one never prevents a Pause. ``holder`` names an
        external client's advisory hold (``set_pause_and_fence``); an
        operator's pause has none."""
        transfer = await self.repository.get(transfer_id)
        if transfer is None:
            raise KeyError(transfer_id)
        # Pause intent is written under the execution-admission lock, so it is
        # ordered against any admission that hands transient input to a start.
        async with self._dispatch_lock:
            await self.repository.set_pause_and_fence(transfer_id, True, holder=holder)
        errors = []
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.execution is None or artifact.state == "completed":
                continue
            executor = self.registry.executor_for_handle(artifact.execution)
            if executor is None:
                errors.append(self._executor_wait_error(artifact.execution.executor_id))
                continue
            observed = await self._converge_execution(artifact, executor)
            if observed is not None and observed.error is not None:
                errors.append(observed.error)
        await self._aggregate(transfer_id)
        return tuple(errors)

    async def resume(self, transfer_id: int, *, held_by: tuple[str, int] | None = None):
        """Resume one transfer. ``held_by`` releases exactly one external
        advisory hold ``(holder, generation)`` and nothing else: when that
        hold is no longer the transfer's standing intent, or processing is
        globally paused, nothing is written and ``None`` is returned (the
        fenced release, ``set_pause_and_fence``). Without it this is the
        operator's Resume, which also lifts a global pause."""
        transfer = await self.repository.get(transfer_id)
        if transfer is None:
            raise KeyError(transfer_id)
        if held_by is not None:
            if not await self.repository.set_pause_and_fence(transfer_id, False, release=held_by):
                return None
        else:
            if await self.repository.globally_paused():
                for other in await self.repository.active():
                    if other.id != transfer_id:
                        async with self._dispatch_lock:
                            await self.repository.set_pause_and_fence(other.id, True)
                await self.repository.global_pause(False)
            await self.repository.set_pause_and_fence(transfer_id, False)
        transfer = await self.repository.get(transfer_id)
        if transfer and transfer.state == TransferState.PAUSED:
            await self.repository.state(transfer_id, TransferState.QUEUED)
        # The transfer is durably admissible and this method holds no transfer
        # lock, so its request-level work need not wait for the artifact
        # recovery below: a running resolution cycle reconsiders it now.
        self._resolution_opportunity(transfer_id)
        errors = []
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.state == "completed":
                continue
            if not await self.recover_artifact(artifact, trigger=RecoveryTrigger.RESUME):
                current = await self._current_artifact(transfer_id, artifact.id)
                if current and current.error:
                    errors.append(current.error)
        await self._aggregate(transfer_id)
        return tuple(errors)

    async def _set_acquisition_gates(self, paused: bool) -> tuple:
        """Engage/release every executor-wide acquisition gate an executor
        declares AND currently reports available. Core already recorded the
        durable global intent (and blocks new admission itself); a gate is an
        executor-local enforcement of it, never proof of quiescence. A gate
        the runtime-limit owner holds because a finite cap cannot currently be
        proven is not released by global resume."""
        errors = []
        for executor in tuple(self.registry.executors.values()):
            identity = executor.descriptor.id
            if not executor.capabilities.acquisition_gate:
                continue
            if not paused and identity in self.runtime.gated:
                self._acquisition_gated.discard(identity)
                continue
            try:
                health = await executor.health()
                if ExecutorRuntimeCapability.ACQUISITION_GATE not in health.available_runtime_capabilities:
                    continue
                result = await executor.set_acquisition_paused(paused)
                if result.error is not None or result.effective_paused is not paused:
                    errors.append(result.error or self._executor_wait_error(identity))
                elif paused:
                    self._acquisition_gated.add(identity)
                else:
                    self._acquisition_gated.discard(identity)
            except Exception:
                errors.append(self._executor_wait_error(identity))
        return tuple(errors)

    async def pause_all(self, *, confirmed: frozenset[str] | None = None):
        """Global pause. ``confirmed`` (the in-app Pause All only): the
        attempts whose restart the operator confirmed; refused unchanged
        while the pause would restart another (``_require_pause_consent``).
        ``None`` -- the tray, integrations, older clients -- pauses as
        before, without asking."""
        async with self._dispatch_lock:
            if confirmed is not None:
                await self._require_pause_consent(None, frozenset(confirmed))
            await self.repository.global_pause(True)
            await self._set_acquisition_gates(True)
        results = {}
        for transfer in await self.repository.active():
            results[transfer.id] = await self.pause(transfer.id)
        return results

    async def resume_all(self):
        async with self._dispatch_lock:
            await self.repository.global_pause(False)
            await self._set_acquisition_gates(False)
        results = {}
        for transfer in await self.repository.active():
            await self.repository.set_pause_and_fence(transfer.id, False)
            results[transfer.id] = await self._readmit(transfer.id)
        # One wake for the batch: every transfer above is durably admissible,
        # and a running resolution cycle reconsiders them all now.
        self._resolution_opportunity(*results)
        return results

    async def _readmit(self, transfer_id: int) -> tuple:
        """Recover every unfinished artifact of a transfer whose pause intent
        has just been lifted."""
        errors = []
        for artifact in await self.repository.artifacts(transfer_id):
            if artifact.state == "completed":
                continue
            if not await self.recover_artifact(artifact, trigger=RecoveryTrigger.RESUME):
                current = await self._current_artifact(transfer_id, artifact.id)
                if current and current.error:
                    errors.append(current.error)
        await self._aggregate(transfer_id)
        return tuple(errors)

    async def pause_intent(self) -> PauseIntent:
        """The durable pause intent right now, external clients' holds included."""
        active = await self.repository.active()
        holds = {}
        for transfer in active:
            if transfer.paused:
                hold = await self.repository.pause_hold(transfer.id)
                if hold and hold["paused"] and hold["holder"]:
                    holds[transfer.id] = (str(hold["holder"]), int(hold["generation"]))
        return PauseIntent(await self.repository.globally_paused(),
                           {transfer.id: transfer.paused for transfer in active}, holds)

    async def record_pause_intent(self, intent: PauseIntent) -> None:
        """Write a recorded pause intent back as the durable intent, through
        the same writers Pause and Resume use -- and nothing else: no gate is
        released and nothing is readmitted. A whole-state operation that
        paused everything to quiesce hands the operator's intent back with
        this before anything captures that state."""
        async with self._dispatch_lock:
            await self.repository.global_pause(intent.globally_paused)
            for transfer in await self.repository.active():
                if transfer.id not in intent.transfers:
                    continue
                hold = intent.holds.get(transfer.id)
                if hold is not None and intent.transfers[transfer.id]:
                    # An external client's hold goes back exactly as granted,
                    # so that client's own fenced release still matches it.
                    await self.repository.set_pause_and_fence(transfer.id, True, holder=hold[0],
                                                              reinstate_generation=hold[1])
                else:
                    await self.repository.set_pause_and_fence(transfer.id, intent.transfers[transfer.id])

    async def restore_pause_intent(self, intent: PauseIntent):
        """Reinstate a recorded pause intent exactly and enforce it: the
        durable intent is written back, and -- unless processing was globally
        paused -- the acquisition gates reopen and only the transfers whose
        own intent is running are readmitted. A transfer the operator paused
        stays paused; unlike Resume All, nothing else's intent is cleared."""
        await self.record_pause_intent(intent)
        if intent.globally_paused:
            return {}
        async with self._dispatch_lock:
            await self._set_acquisition_gates(False)
        results = {}
        for transfer in await self.repository.active():
            if not transfer.paused:
                results[transfer.id] = await self._readmit(transfer.id)
        self._resolution_opportunity(*results)
        return results
