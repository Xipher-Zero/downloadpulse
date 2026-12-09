"""The one oracle for "no challenge loop after a source switch" (real transfer 437).

Shared by the deterministic contract proof
(``test_v1014_switch_challenge_continuation``) and the real-tool witness
(``test_v113_rsync_destination_aware_runtime``), so both judge the same
invariants with the same meaning:

* the switch started a writer;
* no switched-to attempt ends ABSENT (a continued attempt that is lost and
  restarted is the loop's signature);
* at most one new question follows the switch;
* every switched-to attempt that failed carries its error, and every failure
  in an input category (a sign-in or server-identity request) is matched by a
  question -- a disguised sign-in request is never retried as transport.

A violation is reported as text, never raised, so a caller can fail at once
with its own evidence (or, in a negative control, assert that it is seen).
"""
from __future__ import annotations

from transfers.errors import Category

# The categories by which a writer asks for (or is refused) a sign-in or a
# server identity: a failure in one of these is a question, not transport.
INPUT_CATEGORIES = frozenset({
    Category.AUTHENTICATION_FAILED, Category.AUTHORIZATION_FAILED, Category.CREDENTIAL_MISSING,
    Category.CREDENTIAL_EXPIRED, Category.CREDENTIAL_INVALID, Category.HOST_KEY_FAILURE,
})


async def switched_attempts(repository, transfer_id, *, executor_id, existing) -> list:
    """The attempts of ``executor_id`` the switch created: every one of the
    transfer's attempts not already present before it (``existing``)."""
    return [item for item in await repository.executions(transfer_id)
            if item.handle.executor_id == executor_id and item.handle.attempt_id not in existing]


async def loop_violations(repository, transfer_id, *, executor_id, existing, questions_after_switch) -> list[str]:
    """Every loop invariant the switched-to attempts break; ``[]`` when none."""
    switched = await switched_attempts(repository, transfer_id, executor_id=executor_id, existing=existing)
    out = []
    if not switched:
        out.append("switch started no writer")
    out += [f"{item.handle.attempt_id} ended ABSENT" for item in switched if item.state == "absent"]
    if questions_after_switch > 1:
        out.append(f"{questions_after_switch} new questions")
    failed = [item for item in switched if item.state == "failed"]
    out += [f"{item.handle.attempt_id} failed without error" for item in failed if item.error is None]
    asked = [item for item in failed if item.error is not None and item.error.category in INPUT_CATEGORIES]
    if len(asked) > questions_after_switch:
        out.append(f"input failure without a question: {[item.handle.attempt_id for item in asked]}")
    return out
