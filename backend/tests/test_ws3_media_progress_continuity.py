"""WS3.2: a media transfer's established acquisition progress survives
observations that carry no progress evidence.

The replay runs on the real canonical path: the executor's observation ->
``TransferEngine.reconcile_executions`` -> ``TransferRepository.execution``
(the durable attempt progress) -> the shared in-flight projection the
Downloads list, Details and the browser API read. The writer declares the
media executor's own continuation (``FULL_RESTART`` only), so its progress is
in-flight progress, never DP material, exactly as a media download's is.

Component handoff, evolving totals, finalization, a new attempt and
completion only on verified materialization are proven at the media
executor itself (``test_v113_media_downloads.py``) and by the shared
projection's own tests (``test_v113_active_execution_progress_lane.py``).
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

import db.database as database
from executors.media.executor import MediaExecutor
from transfers.models import ExecutionActivity, ExecutionState, TransferProgress
from test_v113_active_execution_progress_lane import _core, _listed
from fake_integrations import MemoryExecutor

pytestmark = pytest.mark.asyncio


class MediaContinuationExecutor(MemoryExecutor):
    """A writer with the media executor's own continuation declaration."""
    capabilities = replace(MemoryExecutor.capabilities, continuation=MediaExecutor.capabilities.continuation)


ACQUIRING = ExecutionActivity(network_active=True, bandwidth_reservation_required=True, progress_expected=True)


async def _observe(core, progress, *, state=ExecutionState.RUNNING, activity=ACQUIRING, progress_reported=True):
    [attempt] = core.executor.jobs
    core.executor.jobs[attempt] = replace(core.executor.jobs[attempt], state=state, progress=progress,
                                          activity=activity, progress_reported=progress_reported)
    await core.engine.reconcile_executions()


async def _observation_fails(core):
    """One reconcile cycle whose executor observation cannot be made: the
    engine records every handle UNKNOWN (``_observe_batch``)."""
    original = core.executor.observe_many

    async def failing(handles):
        raise RuntimeError("observation unavailable")
    core.executor.observe_many = failing
    try:
        await core.engine.reconcile_executions()
    finally:
        core.executor.observe_many = original


async def _stored(core):
    [attempt] = core.executor.jobs
    async with database.get_db() as db:
        row = await db.fetchone("SELECT state,progress FROM execution_attempts WHERE id=?", (attempt,))
    return row["state"], json.loads(row["progress"])


async def _shown(core):
    listed = await _listed(core)
    return listed["active_execution_progress"], listed["active_execution_basis"]


# A media plan's established figure: 40 MiB of an approximate whole, best-effort 37.5%.
ESTABLISHED = TransferProgress(0, 40 << 20, 1 << 20, estimated_percentage=37.5)


async def test_an_observation_that_cannot_be_made_keeps_the_established_figure(tmp_path, monkeypatch):
    core = await _core(tmp_path, monkeypatch, MediaContinuationExecutor)
    await _observe(core, ESTABLISHED)
    assert await _shown(core) == (pytest.approx(37.5), "estimated")

    await _observation_fails(core)
    state, progress = await _stored(core)
    assert state == "unknown"                                   # the lost observation is recorded as such
    assert progress["completed_bytes"] == 40 << 20              # acquired facts are not erased
    assert progress["estimated_percentage"] == pytest.approx(37.5)
    assert progress["acquiring"] is True                        # still an acquisition figure, not "processing"
    assert await _shown(core) == (pytest.approx(37.5), "estimated")

    # The next valid observation advances it.
    await _observe(core, TransferProgress(0, 52 << 20, 1 << 20, estimated_percentage=48.0))
    assert await _shown(core) == (pytest.approx(48.0), "estimated")


async def test_a_reattached_writer_with_nothing_to_report_keeps_the_established_acquisition(tmp_path, monkeypatch):
    """A media worker rediscovered still running after a restart has no native
    records left (``MediaExecutor.observe``: RUNNING, ``progress_reported=False``):
    the attempt keeps its acquired bytes, units and estimate, and its next real
    report advances them."""
    core = await _core(tmp_path, monkeypatch, MediaContinuationExecutor)
    await _observe(core, replace(ESTABLISHED, completed_units=2, total_units=8))
    await _observe(core, TransferProgress(), progress_reported=False)
    state, progress = await _stored(core)
    assert state == "running"
    assert progress["completed_bytes"] == 40 << 20                       # acquired material kept
    assert (progress["completed_units"], progress["total_units"]) == (2, 8)
    assert progress["estimated_percentage"] == pytest.approx(37.5)
    assert progress["bytes_per_second"] == 0                             # no rate it cannot know
    assert await _shown(core) == (pytest.approx(37.5), "estimated")
    # Its next real report advances it.
    await _observe(core, TransferProgress(0, 44 << 20, 1 << 20, 4, 8, estimated_percentage=41.0))
    assert (await _stored(core))[1]["completed_bytes"] == 44 << 20
    assert await _shown(core) == (pytest.approx(50.0), "units")          # exact units now lead the estimate


async def test_a_running_report_without_an_estimate_is_written_as_reported(tmp_path, monkeypatch):
    """No implicit preservation: a reported figure without an estimate is
    evidence as reported (the narrowed candidate-1 estimate rule is gone)."""
    core = await _core(tmp_path, monkeypatch, MediaContinuationExecutor)
    await _observe(core, ESTABLISHED)
    await _observe(core, TransferProgress(100, 60))
    _state, progress = await _stored(core)
    assert progress["estimated_percentage"] is None and progress["completed_bytes"] == 60
    assert await _shown(core) == (pytest.approx(60.0), "bytes")


async def test_stated_loss_is_still_written_never_clamped(tmp_path, monkeypatch):
    """Evidence of less material is evidence: an observation that states a
    lower exact figure replaces the established one (no monotonic override)."""
    core = await _core(tmp_path, monkeypatch, MediaContinuationExecutor)
    await _observe(core, TransferProgress(100, 60))
    assert await _shown(core) == (pytest.approx(60.0), "bytes")
    await _observe(core, TransferProgress(100, 10))
    assert (await _stored(core))[1]["completed_bytes"] == 10
    assert await _shown(core) == (pytest.approx(10.0), "bytes")


async def test_finalization_keeps_the_figure_as_processing_never_complete(tmp_path, monkeypatch):
    core = await _core(tmp_path, monkeypatch, MediaContinuationExecutor)
    await _observe(core, ESTABLISHED)
    await _observe(core, replace(ESTABLISHED, bytes_per_second=0), activity=ExecutionActivity())
    assert await _shown(core) == (pytest.approx(37.5), "processing")
    listed = await _listed(core)
    assert listed["status"] != "completed" and not listed["progress"]
