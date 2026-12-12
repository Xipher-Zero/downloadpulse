"""WS3 BEH-01: a Pause that would discard a running download's progress.

The Downloads projection says, per row, whether pausing now discards that
row's progress (``pause_discards_progress``: its writer would restart and its
executor does not park a paused job), from the writers' durable facts and
their executors' declared capabilities -- never from a site or a filename.
The in-app Pause All and bulk pause ask first (``confirm_restart``): the
server refuses, pausing nothing, while the pause would restart an attempt
nobody confirmed. Without that field (the tray, integrations, older clients)
pausing is exactly as before. Real engine and repository: the
``LedgerExecutor`` can only restart, the ``SpoolExecutor`` exports and
continues its material.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import api.operational_downloads as downloads
import api.routes as routes
from test_v113_downloads_queue_priority import calls, queue_lab, running, submit, writer
from transfers.continuation import ContinuationCapability
from transfers.manual_queue_move import pause_discards_progress
from transfers.models import ExecutionState, ExecutorCapabilities

pytestmark = pytest.mark.asyncio


def _writer(**overrides):
    base = {"paused": 0, "native_transition_from": None, "state": "running", "artifact_state": "downloading",
            "progress": {"acquiring": True}, "continuation": {}}
    return {**base, **overrides}


def _executor(*continuation):
    return SimpleNamespace(capabilities=ExecutorCapabilities(continuation=frozenset(continuation)))


RESTART_ONLY = _executor(ContinuationCapability.FULL_RESTART)
RESUMABLE = _executor(ContinuationCapability.FULL_RESTART, ContinuationCapability.CONTIGUOUS_FROM_OFFSET,
                      ContinuationCapability.IMPORT_EXISTING_MATERIAL, ContinuationCapability.EXPORT_MATERIAL_RANGES)
# Restarts when retired, but Pause parks it natively (quiesce + its own private resume): nothing is lost.
PARKS = _executor(ContinuationCapability.FULL_RESTART, ContinuationCapability.NATIVE_QUIESCE,
                  ContinuationCapability.NATIVE_PRIVATE_RESUME)


async def test_the_rule_is_running_restart_only_work_that_pause_does_not_park():
    assert pause_discards_progress(_writer(), RESTART_ONLY) is True
    # Not started acquiring: nothing to lose (a queued video keeps Pause).
    assert pause_discards_progress(_writer(state="queued"), RESTART_ONLY) is False
    assert pause_discards_progress(_writer(), RESUMABLE) is False
    assert pause_discards_progress(_writer(), PARKS) is False
    # Already paused, finalizing, or in a native transition: no Stop.
    assert pause_discards_progress(_writer(paused=1), RESTART_ONLY) is False
    assert pause_discards_progress(_writer(progress={"acquiring": False}), RESTART_ONLY) is False
    assert pause_discards_progress(_writer(native_transition_from="x"), RESTART_ONLY) is False


async def _rows(core):
    page = await downloads.list_operational_torrents(status=None, search=None, limit=0, offset=0, order="queue",
                                                     application=core.application)
    return {item["id"]: item for item in page["items"]}


async def _lab(tmp_path, monkeypatch):
    """Two slots: a running restart-only download, a running resumable one,
    and a restart-only one still waiting for a slot."""
    core = await queue_lab(tmp_path, monkeypatch, slots=2)
    video = await submit(core, "first", kind="ledger")
    a = await running(core, video, completed=2)
    spool = await submit(core, "second")
    await running(core, spool, completed=1)
    waiting = await submit(core, "third", kind="ledger")
    return core, video, a, spool, waiting


async def test_only_the_running_restart_only_row_says_its_pause_discards_progress(tmp_path, monkeypatch):
    core, video, _a, spool, waiting = await _lab(tmp_path, monkeypatch)
    rows = await _rows(core)
    assert {tid: rows[tid]["pause_discards_progress"] for tid in (video, spool, waiting)} == {
        video: True, spool: False, waiting: False}
    # Paused (the confirmed Stop is the ordinary Pause): no longer projected; Resume restarts it.
    await core.application.pause(video)
    assert (await _rows(core))[video]["pause_discards_progress"] is False


async def _pause_all(core, confirm=None):
    body = None if confirm is None else routes.PauseConsent(confirm_restart=confirm)
    return await routes.pause_processing(body=body, application=core.application)


async def test_in_app_pause_all_asks_first_and_pauses_nothing_until_confirmed(tmp_path, monkeypatch):
    core, video, a, spool, _waiting = await _lab(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as refused:
        await _pause_all(core, [])
    detail = refused.value.detail
    assert refused.value.status_code == 409 and detail["confirmation"] == "restart_required"
    assert detail["code"] == "processing.pause_restart_required" and detail["params"] == {"count": 1}
    assert [(item["transfer_id"], item["attempt_ids"]) for item in detail["transfers"]] == [(video, [a.attempt_id])]
    assert detail["changed"] is False
    # Nothing was paused: no global intent, no transfer intent, no native call.
    assert await core.repository.globally_paused() is False
    assert not (await core.repository.get(video)).paused and not (await core.repository.get(spool)).paused
    await core.engine.tick()
    assert calls(core.restart, "cancel") == [] and core.restart.job_for(a).state == ExecutionState.RUNNING

    # A confirmation of another attempt covers nothing: asked again, changed.
    with pytest.raises(HTTPException) as again:
        await _pause_all(core, ["not-this-attempt"])
    assert again.value.detail["changed"] is True and await core.repository.globally_paused() is False

    result = await _pause_all(core, [a.attempt_id])
    assert result["ok"] is True and await core.repository.globally_paused() is True
    assert (await core.repository.get(video)).paused and (await core.repository.get(spool)).paused


async def test_pause_all_without_the_consent_field_pauses_as_before(tmp_path, monkeypatch):
    """The tray, integrations and older clients send no body: unchanged."""
    core, video, _a, _spool, _waiting = await _lab(tmp_path, monkeypatch)
    result = await _pause_all(core)
    assert result["ok"] is True and await core.repository.globally_paused() is True
    assert (await core.repository.get(video)).paused


async def _bulk(core, ids, confirm=None):
    body = routes.BulkAction(ids=ids, action="pause", **({} if confirm is None else {"confirm_restart": confirm}))
    request = SimpleNamespace(state=SimpleNamespace(principal=None))
    return await routes.bulk_action(body, request, application=core.application)


async def test_in_app_bulk_pause_counts_only_the_selection_and_fences_it_once_confirmed(tmp_path, monkeypatch):
    core, video, a, spool, waiting = await _lab(tmp_path, monkeypatch)
    # A selection without the restart-only download: nothing to confirm.
    assert (await _bulk(core, [spool, waiting], []))["ok"] == 2
    assert (await core.repository.get(spool)).paused and not (await core.repository.get(video)).paused

    with pytest.raises(HTTPException) as refused:
        await _bulk(core, [video], [])
    assert refused.value.status_code == 409 and refused.value.detail["params"] == {"count": 1}
    assert not (await core.repository.get(video)).paused
    assert calls(core.restart, "cancel") == []

    assert (await _bulk(core, [video], [a.attempt_id]))["ok"] == 1
    assert (await core.repository.get(video)).paused
    assert await writer(core, video) is None or calls(core.restart, "cancel") == [a.attempt_id]


async def test_bulk_pause_without_the_consent_field_pauses_as_before(tmp_path, monkeypatch):
    core, video, _a, _spool, _waiting = await _lab(tmp_path, monkeypatch)
    assert (await _bulk(core, [video]))["ok"] == 1
    assert (await core.repository.get(video)).paused


async def test_a_stopped_restart_only_download_restarts_however_little_it_had_acquired():
    """Operator, 2026-12-12: a video stopped before anything arrived is still
    stopped (Restart), never paused: its executor keeps nothing, so there is
    nothing to resume. A resumable one stays paused; no executor, no claim."""
    from transfers.manual_queue_move import resume_restarts
    for progress in ({}, {"completed_bytes": 0, "estimated_percentage": 0}, {"completed_bytes": 5_000_000}):
        attempt = {"progress": progress, "continuation": {}}
        assert resume_restarts(attempt, RESTART_ONLY) is True, progress
        assert resume_restarts(attempt, RESUMABLE) is False, progress
        assert resume_restarts(attempt, None) is False, progress


async def test_after_a_stop_the_paused_row_says_its_resume_restarts(tmp_path, monkeypatch):
    """V5 (1.0.12 validation): a Stop discards the restart-only download's
    progress, so the paused row projects ``resume_restarts`` (its Resume
    reads Restart). A paused resumable download and one paused before it
    started do not; a running row never does."""
    core, video, _a, spool, waiting = await _lab(tmp_path, monkeypatch)
    assert {tid: (await _rows(core))[tid]["resume_restarts"] for tid in (video, spool, waiting)} == {
        video: False, spool: False, waiting: False}
    for tid in (video, spool, waiting):
        await core.application.pause(tid)
    rows = await _rows(core)
    assert {tid: rows[tid]["status"] for tid in (video, spool, waiting)} == {
        video: "paused", spool: "paused", waiting: "paused"}
    assert {tid: rows[tid]["resume_restarts"] for tid in (video, spool, waiting)} == {
        video: True, spool: False, waiting: False}
    # Resumed, it is no longer paused: no Restart.
    await core.application.resume(video)
    assert (await _rows(core))[video]["resume_restarts"] is False
