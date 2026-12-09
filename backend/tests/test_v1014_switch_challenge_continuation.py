"""DP 1.0.14: an answered challenge after a source switch is never a loop.

The deterministic contract owner of real transfer 437's invariant ("no
challenge loop after a switch"), separated from transport health. The real
convergence engine and its one continuation owner
(``_continue_executor_input``) and one recovery owner run unchanged; only the
two writers are scripted fakes, on a controlled clock, with no I/O and no
wall-clock waits:

* source A (``MemoryExecutor``) is writing when the operator switches to the
  equivalent source B;
* B's writer (``SwitchWriter``) refuses its first start with a native sign-in
  failure, which its ``input_requirement`` turns into one question;
* the answer continues that same, already-started attempt (O7);
* that attempt then fails once with a transient REMOTE_RESET (BACKOFF), and
  the retry is started with the lineage's already-accepted answer -- no new
  question -- and completes (O8: a transport retry after an answered
  challenge is not a loop).

The negative control scripts the 437 shape -- the continued attempt is lost
(ABSENT) and the writer asks again -- and proves the shared oracle
(``challenge_loop_oracle.loop_violations``) detects it, so a passing positive
case means something. Scripted counts below only confirm that the stimulus
happened; the contract itself is the oracle.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from challenge_loop_oracle import loop_violations, switched_attempts
from fake_integrations import MemoryExecutor, TransientInputExecutor, neutral_facts
from test_candidate_activation_phase2 import build_engine3
from test_manual_candidate_failover import HostParcelProvider, attach_two
from transfers.errors import Category, Domain, NormalizedError, Origin, Permanence, Retryability, Stage
from transfers.input_required import auth_required, username_password
from transfers.manual_failover import manual_candidate_failover
from transfers.models import (
    Endpoint, ExecutionObservation, ExecutionState, InputField, InputMethod, IntegrationDescriptor, TransferProgress,
    TransferState,
)

pytestmark = pytest.mark.asyncio
USER, PASSWORD = "switch-user-sentinel", "switch-password-sentinel"
TICKS = 40                     # bound of every drive loop: never an open-ended wait
AUTH_REFUSED = "switch-auth"   # the writer's native "sign-in refused" code


class ChallengingSourceProvider(HostParcelProvider):
    """``HostParcelProvider`` whose candidate is reached over a sign-in
    transport: a host-scoped address (so an answer has an authentication
    scope) that accepts a username and password. Its content is unchanged:
    the same strong digest of the same bytes as source A, so the pair is one
    object by that digest, never by sampling."""

    def candidate(self, name="same.bin", *, payload="parcel"):
        return replace(super().candidate(name, payload=payload),
                       endpoints=(Endpoint("vault", f"vault://{self.descriptor.id}.example/{name}"),),
                       accepted_input_methods=(InputMethod.USERNAME_PASSWORD,))


class SwitchWriter(TransientInputExecutor):
    """B's writer, modelled on ``CountingVault``
    (``test_v113_transfer_auth_context``): a start without the answer is
    refused natively; ``start_with_input`` on an attempt that is already
    started (``authorize(handle, "start")`` refused) is the core continuing
    the challenged attempt with its answer; on a fresh attempt it is a new
    writer started with input the core supplied.

    ``forget_continued=False``: the continued attempt transfers a byte (so
    the answer is proven), then its next observation is one REMOTE_RESET;
    a fresh writer started with the answer completes.
    ``forget_continued=True`` (negative control, the 437 shape): the
    continued attempt is lost -- observed ABSENT -- and the writer keeps no
    answer, so every later start is refused and asks again."""

    descriptor = IntegrationDescriptor("switch-writer", "Switch writer", frozenset())
    claim_schemes = frozenset({"vault"})

    def __init__(self, authorize, *, forget_continued=False):
        super().__init__(authorize)
        self.forget_continued = forget_continued
        self.plain_starts: list[str] = []            # attempt ids started without input
        self.input_continuations: list[str] = []     # attempt ids continued with the answer
        self.fresh_input_starts: list[tuple[str, str]] = []   # (attempt id, username) of new writers
        self.transport_failures_served = 0
        self.lost: list[str] = []
        self._reset_due: set[str] = set()
        self._forgot = False

    def _refused(self, request, handle):
        self.start_errors = [NormalizedError(Domain.EXECUTOR, Category.UNMAPPED_EXECUTOR_ERROR, Stage.EXECUTION,
                                             native_code=AUTH_REFUSED)]
        return MemoryExecutor.start(self, request, handle)

    async def start(self, request, handle):
        self.plain_starts.append(handle.attempt_id)
        return await self._refused(request, handle)

    def input_requirement(self, candidate, observation):
        if (observation.state == ExecutionState.FAILED and observation.error is not None
                and observation.error.native_code == AUTH_REFUSED):
            return auth_required(username_password())
        return None

    @staticmethod
    def _accepted(submitted):
        return (submitted.value(InputField.USERNAME), submitted.value(InputField.PASSWORD)) == (USER, PASSWORD)

    async def start_with_input(self, request, handle, submitted):
        attempt = handle.attempt_id
        if not await self.authorize(handle, "start"):
            # The challenged, already-started attempt continues with its answer.
            assert self._accepted(submitted), "the core continued with material that was never given"
            self.input_continuations.append(attempt)
            if self.forget_continued:
                # Accepted, then lost: nothing transferred, and the next
                # observation finds no job (ABSENT). The answer is forgotten.
                self._forgot = True
                self.lost.append(attempt)
                self.jobs.pop(attempt, None)
                return neutral_facts(ExecutionObservation(handle, ExecutionState.RUNNING, TransferProgress(4, 0, 1)))
            observed = neutral_facts(ExecutionObservation(handle, ExecutionState.RUNNING, TransferProgress(4, 1, 1)))
            self.jobs[attempt] = observed
            self._reset_due.add(attempt)
            return observed
        # A new writer the core started with input it already holds.
        self.fresh_input_starts.append((attempt, submitted.value(InputField.USERNAME)))
        if self._forgot or not self._accepted(submitted):
            return await self._refused(request, handle)
        observed = await MemoryExecutor.start(self, request, handle)
        if observed.error is None:
            self.finish(handle)
        return observed

    async def observe(self, handle):
        attempt = handle.attempt_id
        if attempt in self._reset_due and attempt in self.jobs:
            # One transient transport failure after the answer (rsync exit 12's
            # canonical facts, ``executors/rsync/translation.py``).
            self._reset_due.discard(attempt)
            self.transport_failures_served += 1
            current = self.jobs[attempt]
            self.jobs[attempt] = replace(current, state=ExecutionState.FAILED, error=NormalizedError(
                Domain.NETWORK, Category.REMOTE_RESET, Stage.EXECUTION, retryability=Retryability.BACKOFF,
                origin=Origin.REMOTE_SOURCE, permanence=Permanence.TEMPORARY, native_code="12"))
        return await super().observe(handle)


async def _switched_lab(tmp_path, monkeypatch, *, forget_continued=False):
    """A writing on the canonical artifact, then the operator switches to B."""
    engine, repository, providers, _memory, now = await build_engine3(
        tmp_path, monkeypatch, (HostParcelProvider("provider-a"), ChallengingSourceProvider("provider-b")))
    writer = SwitchWriter(repository.authorize_execution, forget_continued=forget_continued)
    engine.registry.register_executor(writer)
    canonical, _source, artifact = await attach_two(engine, repository, *providers)
    await engine.reconcile_executions()
    artifact = (await repository.artifacts(canonical.id))[0]
    assert artifact.execution is not None and artifact.execution.executor_id == MemoryExecutor.descriptor.id
    assert await engine.challenges.current(canonical.id) is None
    existing = {item.handle.attempt_id for item in await repository.executions(canonical.id)}
    wanted = artifact.candidates[1]
    assert wanted.provider_id == "provider-b"
    result = await manual_candidate_failover(engine, canonical.id, artifact.id, str(wanted.id))
    assert result["candidate_id"] == str(wanted.id), result
    return engine, repository, writer, canonical, existing, now


async def _drive(engine, repository, transfer_id, now, asked):
    """Advance the controlled clock one step per tick, answering each new
    question once with the right answer, until the transfer is terminal or
    the bound is reached."""
    for _ in range(TICKS):
        now[0] += 5
        await engine.tick()
        current = await engine.challenges.current(transfer_id)
        if current is not None and current.id not in {item.id for item in asked}:
            asked.append(current)
            await engine.submit_input(transfer_id, current.id, "username_password",
                                      {"username": USER, "password": PASSWORD})
        if (await repository.get(transfer_id)).state in {TransferState.COMPLETED, TransferState.FAILED}:
            break


async def test_a_retry_after_an_answered_switch_challenge_is_not_a_loop(tmp_path, monkeypatch):
    engine, repository, writer, transfer, existing, now = await _switched_lab(tmp_path, monkeypatch)
    asked = []
    await _drive(engine, repository, transfer.id, now, asked)

    assert await loop_violations(repository, transfer.id, executor_id=writer.descriptor.id, existing=existing,
                                 questions_after_switch=len(asked)) == []
    assert (await repository.get(transfer.id)).state == TransferState.COMPLETED
    # The scripted stimulus happened, through the real owners:
    (question,) = asked                                            # one question after the switch
    assert writer.plain_starts == [question.operation_id]          # the switch-created attempt asked
    assert writer.input_continuations == [question.operation_id]   # O7: the answer continued that attempt
    assert writer.transport_failures_served == 1                   # one transient failure after the answer
    # O8: the retry is a new writer started with the lineage's answer -- no new question.
    assert [user for _attempt, user in writer.fresh_input_starts] == [USER]
    switched = await switched_attempts(repository, transfer.id, executor_id=writer.descriptor.id, existing=existing)
    assert question.operation_id in {item.handle.attempt_id for item in switched}
    failed = [item for item in switched if item.state == "failed"]
    assert [item.error.category for item in failed] == [Category.REMOTE_RESET], failed


async def test_the_oracle_detects_a_real_challenge_loop(tmp_path, monkeypatch):
    """Negative control: the continued attempt is lost (ABSENT) and the writer
    asks again -- the oracle must report both."""
    engine, repository, writer, transfer, existing, now = await _switched_lab(tmp_path, monkeypatch,
                                                                             forget_continued=True)
    asked = []
    await _drive(engine, repository, transfer.id, now, asked)

    assert writer.input_continuations and writer.lost, "the scripted loss never happened"
    problems = await loop_violations(repository, transfer.id, executor_id=writer.descriptor.id, existing=existing,
                                     questions_after_switch=len(asked))
    assert any("ABSENT" in problem for problem in problems), problems
    assert any("new questions" in problem for problem in problems), (problems, len(asked))
