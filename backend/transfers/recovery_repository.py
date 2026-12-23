"""Canonical durable recovery repository owner.

Current recovery state lives in the canonical ``artifact_recovery_state`` row
(``transfers.repository.TransferRepository._recovery_snapshot`` /
``_save_recovery_snapshot``). This owner extends that current-state model
with the durable per-artifact claim/fence, quiescence, refresh single-flight,
and structured application/decision provenance (recorded SOLELY in the sparse
``recovery_audit`` trail via ``_append_recovery_audit`` -- never duplicated
into current state). It does not create a second recovery policy or state
store.

Claims are exclusive across all trigger types, including ``USER_RETRY``.
Operator authority changes what the common recovery machinery may do after it
owns the artifact; it does not authorize stealing an in-flight productive
claim.
"""
from __future__ import annotations

from db.database import get_db
from db.event_journal import record as journal
from transfers import codec, journal_events as je
from transfers._repository_base import DemandChanged
from transfers.errors import NormalizedError
from transfers.manual_repository import TransferRepository as _QualifiedRepository
from transfers.models import new_identity
from transfers.policy import REMOTE_PRESSURE_BACKOFF_STEPS, failure_signature, remote_source_pressure
from transfers.recovery_execution import RecoveryClaim, RecoveryTrigger


class TransferRepository(_QualifiedRepository):
    """Single production owner for durable recovery claim/fence/quiescence/
    refresh/audit behavior (DP 1.0.12 leveling remediation, ARCH-001)."""

    # ------------------------------------------------------------------
    # Durable claim / fence
    # ------------------------------------------------------------------

    async def claim_recovery(
        self,
        artifact_id: int,
        trigger: RecoveryTrigger,
        now: float,
        *,
        lease_seconds: float = 300.0,
        expected_demand=None,
    ) -> RecoveryClaim | None:
        trigger = RecoveryTrigger(trigger)
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                """SELECT f.torrent_id,f.local_path,f.recovery_failures,f.recovery_refreshes
                   FROM download_files f WHERE f.id=?""",
                (artifact_id,),
            )
            if not row:
                await db.rollback()
                return None
            # An operator's claim is authorized against the demand it saw.
            if not await self.hold_demand(db, int(row["torrent_id"]), expected_demand):
                await db.rollback()
                raise DemandChanged(int(row["torrent_id"]))
            snapshot = await self._recovery_snapshot(db, artifact_id, row=row)
            token = snapshot.get("recovery_claim_token")
            claim_until = float(snapshot.get("recovery_claim_until") or 0)
            # An active, unexpired claim is exclusive across EVERY trigger,
            # including USER_RETRY -- operator authority changes what the
            # recovery machinery may do once it owns the artifact, it does
            # not authorize stealing an in-flight productive claim.
            if token and claim_until > float(now):
                await db.rollback()
                return None
            generation = int(snapshot.get("recovery_generation") or 0) + 1
            token = new_identity()
            decision_id = f"{artifact_id}:{int(snapshot.get('recovery_epoch') or 0)}:{generation}"
            snapshot.update({
                "recovery_generation": generation,
                "recovery_claim_token": token,
                "recovery_claim_trigger": trigger.value,
                "recovery_claim_until": float(now) + max(1.0, float(lease_seconds)),
                "recovery_claim_id": decision_id,
            })
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), artifact_id, snapshot,
            )
            # durable_target is historical (sparse-audit-only, never current
            # state in any shape).
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), artifact_id, "claim",
                trigger=trigger.value, generation=generation, decision_id=decision_id,
                durable_target=str(row.get("local_path") or ""),
            )
            await db.commit()
        return RecoveryClaim(
            artifact_id=artifact_id,
            token=token,
            generation=generation,
            trigger=trigger,
            decision_id=decision_id,
            target=str(row.get("local_path") or ""),
        )

    async def renew_recovery_claim(
        self,
        claim: RecoveryClaim,
        now: float,
        *,
        lease_seconds: float = 300.0,
    ) -> bool:
        """Extend a still-current fence immediately before a productive mutation."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
                or float(snapshot.get("recovery_claim_until") or 0) <= float(now)
            ):
                await db.rollback()
                return False
            snapshot["recovery_claim_until"] = float(now) + max(1.0, float(lease_seconds))
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            await db.commit()
        return True

    async def recovery_claim_current(self, claim: RecoveryClaim, *, now: float | None = None) -> bool:
        async with get_db() as db:
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
        if snapshot.get("recovery_claim_token") != claim.token:
            return False
        if int(snapshot.get("recovery_generation") or 0) != claim.generation:
            return False
        if now is not None and float(snapshot.get("recovery_claim_until") or 0) <= float(now):
            return False
        return True

    @classmethod
    async def recovery_claim_current_in_db(
        cls,
        db,
        claim: RecoveryClaim,
        *,
        now: float | None = None,
    ) -> bool:
        """Validate a recovery fence inside an already-open mutation transaction."""
        row = await db.fetchone(
            "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
            (claim.artifact_id,),
        )
        if not row:
            return False
        snapshot = await cls._recovery_snapshot(db, claim.artifact_id, row=row)
        if snapshot.get("recovery_claim_token") != claim.token:
            return False
        if int(snapshot.get("recovery_generation") or 0) != claim.generation:
            return False
        if now is not None and float(snapshot.get("recovery_claim_until") or 0) <= float(now):
            return False
        return True

    async def finish_recovery_claim(
        self,
        claim: RecoveryClaim,
        *,
        action: str | None = None,
        reason: str | None = None,
        outcome: str | None = None,
        execution_attempt: str | None = None,
        execution_identity: str | None = None,
        candidate_id: str | None = None,
        candidate_changed: bool = False,
        reconstruction_reason: str | None = None,
        retirement_reason: str | None = None,
    ) -> bool:
        """Release the fence without erasing structured facts recorded earlier."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                """SELECT torrent_id,recovery_failures,recovery_refreshes,local_path
                   FROM download_files WHERE id=?""",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            snapshot.update({
                "recovery_claim_token": None,
                "recovery_claim_trigger": None,
                "recovery_claim_until": 0.0,
                "recovery_claim_id": None,
                # last_applied_action/reason are surfaced by the bounded
                # Downloads/Dashboard projection (api/operational_downloads.py,
                # artifact_presentation_facts) as live explanatory text, so
                # they stay real current-state columns even though nothing in
                # the backend policy engine branches on them (presentation is
                # explicitly permitted to read audit-shaped facts; keeping
                # them here avoids re-deriving "latest applied action" from a
                # kind-specific audit-event join for a live list page).
                "last_applied_action": action,
                "last_applied_reason": reason,
            })
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            # Everything else here is historical/audit trivia never read
            # back for a policy decision: recorded SOLELY in the sparse
            # audit trail, never duplicated into current state.
            audit_fields: dict = {
                "action": action, "reason": reason, "outcome": outcome,
                "last_applied_trigger": claim.trigger.value,
                "last_application_outcome": outcome,
                "last_execution_attempt": execution_attempt,
                "last_execution_identity": execution_identity,
                "durable_target": str(row.get("local_path") or ""),
            }
            if reconstruction_reason is not None:
                audit_fields["last_reconstruction_reason"] = str(reconstruction_reason)
            if retirement_reason is not None:
                audit_fields["last_execution_retirement_reason"] = str(retirement_reason)
            if candidate_changed:
                audit_fields["candidate_changed"] = True
            if candidate_id is not None:
                audit_fields["last_candidate_id"] = str(candidate_id)
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "finish_claim", **audit_fields,
            )
            await db.commit()
        return True

    # ------------------------------------------------------------------
    # Pause/resume fencing
    # ------------------------------------------------------------------

    async def set_pause_and_fence(self, transfer_id: int, paused: bool, *, claimed_only: bool = False,
                                  holder: str | None = None, release: tuple[str, int] | None = None,
                                  reinstate_generation: int | None = None) -> bool:
        """Atomically publish Pause/Resume intent and fence every older recovery owner.

        Every write advances the intent's ``generation`` and records its
        ``holder``: ``None`` for an operator's or DownloadPulse's own control,
        or the advisory hold an external client was granted (``external``).
        ``release`` is the one fenced release of such a hold: the intent is
        lifted only while it is still exactly that hold -- paused, the same
        holder, the same generation -- and processing is not globally paused,
        checked in this transaction. Any later write (an operator's pause in
        the same second included) changed the generation, so the release is
        refused: returns False and writes nothing. Otherwise True.

        ``claimed_only`` fences exactly the artifacts that hold a recovery
        claim (a token, expired or not) -- the only artifacts an older
        recovery owner can still act on: an artifact without a token has no
        owner to invalidate. Its cost scales with outstanding claims, not
        with decomposition size (an operator route switch's own fence).

        Pausing releases any continuation reservation this transfer's
        artifacts are holding. Dispatch is not legally permitted while
        paused, so a reservation surviving a pause would consume real
        capacity for up to its full bound (``max(300, max_retry_delay)``
        seconds) for no reachable purpose; an artifact resumed later
        re-earns admission the ordinary way rather than resurrecting a
        stale hold.
        """
        if reinstate_generation is not None and not (paused and holder):
            raise ValueError("only a paused external hold is reinstated with its generation")
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            if release is not None:
                hold = await db.fetchone(
                    "SELECT paused, holder, generation FROM transfer_pause_intents WHERE torrent_id=?", (transfer_id,))
                globally = await db.fetchone("SELECT value FROM transfer_controls WHERE key='paused'")
                if (hold is None or not hold["paused"] or hold["holder"] != release[0]
                        or int(hold["generation"]) != int(release[1]) or (globally and globally["value"] == "1")):
                    await db.rollback()
                    return False
            if reinstate_generation is None:
                await db.execute(
                    """INSERT INTO transfer_pause_intents(torrent_id,paused,holder,generation) VALUES(?,?,?,1)
                       ON CONFLICT(torrent_id) DO UPDATE
                       SET paused=excluded.paused,holder=excluded.holder,
                           generation=transfer_pause_intents.generation+1,updated_at=CURRENT_TIMESTAMP""",
                    (transfer_id, int(paused), holder if paused else None),
                )
            else:
                # A recorded external hold handed back exactly as it was granted
                # (``record_pause_intent``): the whole-state operation whose
                # drain overrode it never owned it, so its own fenced release
                # must still match.
                await db.execute(
                    """INSERT INTO transfer_pause_intents(torrent_id,paused,holder,generation) VALUES(?,1,?,?)
                       ON CONFLICT(torrent_id) DO UPDATE
                       SET paused=1,holder=excluded.holder,generation=excluded.generation,
                           updated_at=CURRENT_TIMESTAMP""",
                    (transfer_id, holder, int(reinstate_generation)),
                )
            await db.execute(
                "UPDATE download_files SET continuation_reservation_expires_at=NULL WHERE torrent_id=?",
                (transfer_id,),
            )
            rows = await db.fetchall(
                """SELECT id,torrent_id,recovery_failures,recovery_refreshes,local_path
                   FROM download_files f WHERE torrent_id=? AND request_id IS NOT NULL
                   AND COALESCE(mirror_state,'')!='standby'
                   AND (?=0 OR EXISTS(SELECT 1 FROM artifact_recovery_state s
                        WHERE s.artifact_id=f.id AND s.recovery_claim_token IS NOT NULL))""",
                (transfer_id, int(claimed_only)),
            )
            for row in rows:
                artifact_id = int(row["id"])
                snapshot = await self._recovery_snapshot(db, artifact_id, row=row)
                snapshot.update({
                    "recovery_generation": int(snapshot.get("recovery_generation") or 0) + 1,
                    "recovery_claim_token": None,
                    "recovery_claim_trigger": None,
                    "recovery_claim_until": 0.0,
                    "recovery_claim_id": None,
                })
                await self._save_recovery_snapshot(
                    db, int(row["torrent_id"]), artifact_id, snapshot,
                )
                await self._append_recovery_audit(
                    db, int(row["torrent_id"]), artifact_id, "pause_fence", paused=bool(paused),
                    last_application_outcome="paused" if paused else "resume_requested",
                    durable_target=str(row.get("local_path") or ""),
                )
            await db.commit()
        return True

    async def pause_hold(self, transfer_id: int) -> dict | None:
        """The transfer's standing pause intent -- ``paused``, ``holder``,
        ``generation`` -- or ``None`` when it has none."""
        async with get_db() as db:
            return await db.fetchone(
                "SELECT paused, holder, generation FROM transfer_pause_intents WHERE torrent_id=?",
                (int(transfer_id),))

    # ------------------------------------------------------------------
    # Quiescence
    # ------------------------------------------------------------------

    async def record_recovery_quiescence(
        self,
        claim: RecoveryClaim,
        *,
        reason: str,
        wake_condition: str,
        blocked_retry_at: float = 0.0,
    ) -> bool:
        """Publish nonproductive lifecycle truth while preserving reusable native work."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                """SELECT torrent_id,recovery_failures,recovery_refreshes,local_path,
                          retry_at,execution_attempt_id
                   FROM download_files WHERE id=?""",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            retry_at = max(float(row.get("retry_at") or 0), float(blocked_retry_at or 0))
            state = "error" if reason == "recovery_exhausted" else "recovery_wait"
            await db.execute(
                """UPDATE download_files SET status=?,retry_at=?,updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (state, retry_at, claim.artifact_id),
            )
            entered = snapshot.get("quiescence_reason") != str(reason)
            snapshot["quiescence_reason"] = str(reason)
            snapshot["wake_condition"] = str(wake_condition)
            snapshot["blocked_retry_at"] = max(
                float(snapshot.get("blocked_retry_at") or 0), retry_at,
            )
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            # durable_target/partial_state_preserved are historical
            # (sparse-audit-only, never current state in any shape).
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "quiescence_enter",
                reason=str(reason), wake_condition=str(wake_condition),
                durable_target=str(row.get("local_path") or ""), partial_state_preserved=True,
            )
            if entered:
                await journal(db, je.recovery_quiesced(transfer_id=int(row["torrent_id"]),
                                                       artifact_id=claim.artifact_id, reason=str(reason)))
            await db.commit()
        return True

    async def clear_recovery_quiescence(self, claim: RecoveryClaim) -> bool:
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            snapshot["quiescence_reason"] = None
            snapshot["wake_condition"] = None
            snapshot["blocked_retry_at"] = 0.0
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "quiescence_exit",
            )
            await db.commit()
        return True

    # ------------------------------------------------------------------
    # Source-failure accounting
    # ------------------------------------------------------------------

    async def record_source_failure_once(
        self,
        artifact_id: int,
        error: NormalizedError,
        failure_identity: str,
    ) -> tuple[int, int, bool]:
        """Consume one no-progress failure for one durable failure identity.

        ``<identity>#<occurrence>`` is one distinct occurrence of the failure
        ``<identity>`` (a provider's refusal of one dispatch,
        ``TransferEngine._failure_identity``) and counts once; a bare
        ``<identity>`` reported again is the failure last counted -- whichever
        occurrence of it that was -- and counts nothing."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (artifact_id,),
            )
            if not row:
                await db.rollback()
                raise KeyError(artifact_id)
            snapshot = await self._recovery_snapshot(db, artifact_id, row=row)
            identity = f"{int(snapshot.get('recovery_epoch') or 0)}:{failure_identity}"
            failures_before = int(row.get("recovery_failures") or 0)
            refreshes = int(row.get("recovery_refreshes") or 0)
            last = snapshot.get("last_failure_identity")
            if last == identity or ("#" not in identity and str(last or "").partition("#")[0] == identity):
                await db.rollback()
                return failures_before, refreshes, False
            cursor = await db.execute(
                "UPDATE download_files SET recovery_failures=recovery_failures+1 WHERE id=?",
                (artifact_id,),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                raise KeyError(artifact_id)
            failures = failures_before + 1
            signature = failure_signature(error)
            snapshot["consecutive_no_progress_failures"] = failures
            snapshot["failures_since_meaningful_progress"] = int(
                snapshot.get("failures_since_meaningful_progress") or 0
            ) + 1
            snapshot["same_signature_failures"] = (
                int(snapshot.get("same_signature_failures") or 0) + 1
                if snapshot.get("failure_signature") == signature else 1
            )
            snapshot["failure_signature"] = signature
            snapshot["last_failure_identity"] = identity
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), artifact_id, snapshot,
            )
            # last_budget_before/after are historical (sparse-audit-only,
            # never current state).
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), artifact_id, "source_failure",
                failures=failures,
                last_budget_before={"failures": failures_before, "refreshes": refreshes},
                last_budget_after={"failures": failures, "refreshes": refreshes},
            )
            await db.commit()
        return failures, refreshes, True

    # ------------------------------------------------------------------
    # Decision / application audit
    # ------------------------------------------------------------------

    async def record_phase3_decision(
        self,
        claim: RecoveryClaim,
        *,
        decision_id: str,
        action: str,
        reason: str,
        error: NormalizedError | None = None,
        completed_bytes: int | None = None,
        outcome=None,
        attempt_id: str | None = None,
        occurrence: str | None = None,
    ) -> bool:
        """Persist structured classification + policy decision facts under the fence.

        ``outcome``: what execution attempt ``attempt_id`` ended with, where the
        decision itself records it (a refusal no failure budget counts). It is
        written in this same transaction, so neither exists without the other
        and a stale claim writes neither; and once for its ``occurrence`` (the
        attempt; with none, the failure's own identity), however often that is
        decided on, whatever was decided in between: the decision that wrote it
        names the occurrence in its audit record (``outcome_of``)."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            snapshot["recovery_decision_id"] = str(decision_id)
            snapshot["decision_action"] = str(action)
            snapshot["decision_reason"] = str(reason)
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            # Classification/epoch-at-decision/byte-delta facts are never
            # read back for a policy decision -- historical explainability
            # only, recorded SOLELY in the sparse audit trail, never
            # duplicated into current state in any shape.
            audit_fields: dict = {
                "decision_id": str(decision_id), "action": str(action), "reason": str(reason),
                "decision_recovery_epoch": int(snapshot.get("recovery_epoch") or 0),
            }
            if isinstance(error, NormalizedError):
                audit_fields["failure_classification"] = {
                    "domain": error.domain.value,
                    "category": error.category.value,
                    "stage": error.stage.value,
                    "retryability": error.retryability.value,
                    "permanence": error.permanence.value,
                    "origin": error.origin.value,
                }
                audit_fields["classification_confidence"] = error.confidence.value
                audit_fields["classification_evidence"] = error.evidence_basis.value
            if completed_bytes is not None:
                value = max(0, int(completed_bytes))
                # The only prior value of bytes_at_failure now reachable is
                # whatever the sparse audit trail itself last recorded --
                # there is no current-state copy to diff against anymore.
                previous_facts = await self._historical_audit_facts(
                    db, claim.artifact_id, int(row["torrent_id"]),
                )
                previous = previous_facts.get("bytes_at_failure")
                audit_fields["bytes_since_prior_failure"] = (
                    None if previous is None else max(0, value - int(previous))
                )
                audit_fields["bytes_at_failure"] = value
            if outcome is not None and await db.fetchone(
                """SELECT 1 FROM application_events WHERE transfer_id=? AND kind='recovery_audit'
                   AND json_extract(detail,'$.outcome_of')=? LIMIT 1""",
                (int(row["torrent_id"]), str(occurrence)),
            ) is None:
                await db.execute(
                    "INSERT INTO transfer_outcomes(transfer_id,attempt_id,kind,payload) VALUES(?,?,?,?)",
                    (int(row["torrent_id"]), attempt_id, outcome.kind, codec.dump(outcome)),
                )
                audit_fields["outcome_of"] = str(occurrence)
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "decision", **audit_fields,
            )
            await journal(db, je.recovery_decided(
                transfer_id=int(row["torrent_id"]), artifact_id=claim.artifact_id, decision_id=decision_id,
                action=action, reason=reason, error=error if isinstance(error, NormalizedError) else None))
            await db.commit()
        return True

    async def record_phase3_application(
        self,
        claim: RecoveryClaim,
        *,
        action: str,
        reason: str,
        reconstruction_reason: str | None = None,
        retirement_reason: str | None = None,
        target_change_reason: str | None = None,
        partial_preserved: bool = True,
    ) -> bool:
        """Persist execution-application facts separately from policy classification."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                """SELECT torrent_id,recovery_failures,recovery_refreshes,local_path
                   FROM download_files WHERE id=?""",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            # Every field this method records is historical/audit trivia --
            # never read back for a policy decision -- so this is a pure
            # sparse audit append; it never touches the current-state row
            # at all.
            audit_fields: dict = {
                "action": str(action), "reason": str(reason),
                "durable_target": str(row.get("local_path") or ""),
                "partial_state_preserved": bool(partial_preserved),
                "target_change_reason": target_change_reason,
            }
            if action == "refresh_candidate":
                audit_fields["last_refresh_reason"] = str(reason)
            if action == "try_alternate_candidate":
                audit_fields["last_candidate_switch_reason"] = str(reason)
            if action == "fail_permanently":
                audit_fields["last_terminalization_reason"] = str(reason)
            if reconstruction_reason is not None:
                audit_fields["last_reconstruction_reason"] = str(reconstruction_reason)
            if retirement_reason is not None:
                audit_fields["last_execution_retirement_reason"] = str(retirement_reason)
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "application", **audit_fields,
            )
            await db.commit()
        return True

    async def retire_stale_materialization_if_claim_current(
        self, claim: RecoveryClaim, artifact_id: int, transfer_id: int, request_id: str,
    ) -> bool:
        """Atomically fence STALE retirement's detach/requeue mutation behind
        the SAME recovery claim ``_cancel_and_confirm_stopped`` already
        confirmed terminal (Gate 9 revision-7 rejection: the prior sequence
        -- revalidate the claim, THEN separately call ``artifact_state()``/
        ``retry_requests()`` -- left a window between that check and the
        mutation where a concurrent recovery owner (e.g. a pause/resume fence
        via ``set_pause_and_fence``) could advance ``recovery_generation``,
        making the claim stale while the caller still went on to perform the
        detach/requeue as an independent, unfenced transaction. Verifying the
        claim and performing the detach + release + requeue inside ONE
        ``BEGIN IMMEDIATE`` transaction makes that window structurally
        impossible: either both happen together, or neither does.

        Replicates ``TransferRepository.artifact_state(artifact_id,
        "unresolved", release=True)`` followed by
        ``TransferRepository.retry_requests(transfer_id, request_id=request_id)``
        -- never a parallel policy decision -- fenced by the same claim
        token/generation check every other claim-scoped mutation in this
        module uses.
        """
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                """SELECT torrent_id,recovery_failures,recovery_refreshes,execution_attempt_id
                   FROM download_files WHERE id=?""",
                (artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            current_execution_id = row.get("execution_attempt_id")
            cursor = await db.execute(
                """UPDATE download_files SET status='unresolved',normalized_error=NULL,retry_at=0,
                    execution_attempt_id=NULL,continuation_reservation_expires_at=NULL,
                    updated_at=CURRENT_TIMESTAMP
                    WHERE id=? AND torrent_id IN (SELECT id FROM torrents
                        WHERE status NOT IN ('deleted','consolidated','cancelled'))""",
                (artifact_id,),
            )
            if not cursor.rowcount:
                await db.rollback()
                return False
            if current_execution_id:
                await db.execute(
                    """UPDATE execution_attempts SET authorized=0,updated_at=CURRENT_TIMESTAMP
                        WHERE id=? AND state IN ('failed','absent','cancelled','succeeded')""",
                    (current_execution_id,),
                )
            await db.execute(
                """UPDATE transfer_requests SET state='pending',retry_at=0,error=NULL
                    WHERE transfer_id=? AND transfer_id IN
                        (SELECT id FROM torrents WHERE status NOT IN ('completed','consolidated','deleted','cancelled'))
                        AND id=?""",
                (transfer_id, request_id),
            )
            # No audit append here: this mirrors ``artifact_state()``/
            # ``retry_requests()`` (neither of which touches the sparse
            # audit trail either) plus the atomic claim fence -- nothing
            # more. The caller (``_reconcile_unauthorized_existing_
            # execution``'s ``finally`` block) already records the
            # "retired"/``materialization_superseded`` provenance via
            # ``record_phase3_application``/``finish_recovery_claim`` once
            # it observes this call actually succeeded; duplicating that
            # here would create two audit rows for one fact.
            await db.commit()
        return True

    # ------------------------------------------------------------------
    # Refresh single-flight
    # ------------------------------------------------------------------

    async def reserve_recovery_refresh(
        self,
        claim: RecoveryClaim,
        decision_id: str,
        *,
        limit: int = 1,
        spends_budget: bool = True,
    ) -> bool:
        """Idempotently reserve the core-selected refresh exactly once.

        ``spends_budget=False``: a renewal of a candidate nothing refused
        (``RecoveryDecision.spends_refresh_budget``) -- reserved and audited
        alike, the epoch's refresh budget neither asked nor spent."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            if snapshot.get("last_refresh_decision_id") == decision_id:
                await db.rollback()
                return True
            refreshes = int(row.get("recovery_refreshes") or 0)
            spent = refreshes
            if spends_budget:
                if refreshes >= max(1, int(limit)):
                    await db.rollback()
                    return False
                cursor = await db.execute(
                    """UPDATE download_files SET recovery_refreshes=recovery_refreshes+1
                       WHERE id=? AND recovery_refreshes=?""",
                    (claim.artifact_id, refreshes),
                )
                if cursor.rowcount != 1:
                    await db.rollback()
                    return False
                spent = refreshes + 1
                snapshot["candidate_refreshes"] = max(int(snapshot.get("candidate_refreshes") or 0), spent)
            snapshot["last_refresh_decision_id"] = str(decision_id)
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            # last_budget_before/after are historical (sparse-audit-only,
            # never current state).
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "refresh_reserved",
                decision_id=str(decision_id),
                last_budget_before={"failures": int(row.get("recovery_failures") or 0), "refreshes": refreshes},
                last_budget_after={"failures": int(row.get("recovery_failures") or 0), "refreshes": spent},
            )
            await db.commit()
        return True

    async def source_refusals(self, artifact_id: int, candidate_id: str) -> tuple[int, str | None]:
        """How many of the candidate's latest attempts, in a row, ended with a
        remote-pressure refusal (``policy.remote_source_pressure``) and the
        latest such attempt; ``(0, None)`` when its last one did not.

        Read from the durable attempts, newest first and at most
        ``REMOTE_PRESSURE_BACKOFF_STEPS`` of them: no counter of its own. An
        attempt that got further than the one before it begins the row anew."""
        async with get_db() as db:
            rows = await db.fetchall(
                """SELECT e.id,e.error,e.progress,p.candidate_id FROM execution_attempt_provenance p
                   JOIN execution_attempts e ON e.id=p.execution_attempt_id
                   WHERE p.artifact_id=? ORDER BY p.ordinal DESC LIMIT ?""",
                (artifact_id, REMOTE_PRESSURE_BACKOFF_STEPS))
        count, latest, newer = 0, None, None
        for row in rows:
            error = codec.error(row["error"])
            if str(row["candidate_id"]) != candidate_id or error is None or not remote_source_pressure(error):
                break
            completed = int(codec.load(row["progress"], {}).get("completed_bytes") or 0)
            if newer is not None and newer > completed:
                break
            count, latest, newer = count + 1, latest or str(row["id"]), completed
        return count, latest

    async def begin_recovery_refresh(
        self,
        claim: RecoveryClaim,
        record,
        provider_id: str,
        decision_id: str,
    ):
        """Single-flight durable refresh attempt for one core decision."""
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return None
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
                or snapshot.get("last_refresh_decision_id") != decision_id
            ):
                await db.rollback()
                return None
            previous = snapshot.get("refresh_inflight_attempt_id")
            if (
                previous
                and snapshot.get("refresh_inflight_decision_id") == decision_id
            ):
                attempt = await db.fetchone(
                    "SELECT id,state,error,result FROM resolution_attempts WHERE id=?",
                    (previous,),
                )
                await db.rollback()
                return {
                    "attempt_id": previous,
                    "created": False,
                    "state": (attempt or {}).get("state"),
                    "error": (attempt or {}).get("error"),
                    "result": (attempt or {}).get("result"),
                }
            identity = new_identity()
            await db.execute(
                "INSERT INTO resolution_attempts(id,request_id,provider_id,state) VALUES(?,?,?,'started')",
                (identity, record.id, provider_id),
            )
            await self._begin_route_provenance(
                db, identity, record.transfer_id, record.id, provider_id, operation="refresh",
            )
            snapshot["refresh_inflight_decision_id"] = str(decision_id)
            snapshot["refresh_inflight_attempt_id"] = identity
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            await self._append_recovery_audit(
                db, int(row["torrent_id"]), claim.artifact_id, "refresh_begin",
                decision_id=str(decision_id), attempt_id=identity,
            )
            await db.commit()
        return {
            "attempt_id": identity,
            "created": True,
            "state": "started",
            "error": None,
            "result": None,
        }

    async def clear_recovery_refresh_inflight(
        self,
        claim: RecoveryClaim,
        decision_id: str,
    ) -> bool:
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await db.fetchone(
                "SELECT torrent_id,recovery_failures,recovery_refreshes FROM download_files WHERE id=?",
                (claim.artifact_id,),
            )
            if not row:
                await db.rollback()
                return False
            snapshot = await self._recovery_snapshot(db, claim.artifact_id, row=row)
            if (
                snapshot.get("recovery_claim_token") != claim.token
                or int(snapshot.get("recovery_generation") or 0) != claim.generation
            ):
                await db.rollback()
                return False
            if snapshot.get("refresh_inflight_decision_id") == decision_id:
                snapshot["refresh_inflight_decision_id"] = None
                snapshot["refresh_inflight_attempt_id"] = None
            await self._save_recovery_snapshot(
                db, int(row["torrent_id"]), claim.artifact_id, snapshot,
            )
            await db.commit()
        return True
