"""Delete's own choice to also delete the completed downloaded files.

The choice is the operator's explicit consent for one Delete: recorded with
the tombstone on the attempt that wrote each completed file, and honored only
for that exact recorded file, only while nothing else needs it. Without it a
Delete keeps completed material, exactly as before. Production engine,
repository, application and bulk route over the ledger fakes; every assertion
is about the files on disk as well as the answer.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import db.database as database
from api import routes
from application.service import ApplicationService
from auth.accounts import Role
from auth.permissions import Principal
from executor_fakes import artifact_of, ledger_core, submit_ledger
from transfers import filesystem
from transfers.cohorts import reopen_unverified_associations
from transfers.errors import Category, Domain, NormalizedError, Stage, TransferError
from transfers.models import (
    MaterializationKind, MaterializationResult, MaterializedEntry, SubmissionDemand, TransferRequest, TransferState,
)
from transfers.repository import DemandChanged

pytestmark = pytest.mark.asyncio

NOTHING = {"deleted": 0, "missing": 0, "kept": 0, "failed": 0, "pending": 0}


async def world(tmp_path, monkeypatch, payload="movie.bin", *, account=None):
    """One completed download: ``(core, transfer id, artifact, its path)``."""
    core = await ledger_core(tmp_path, monkeypatch)
    core.application = ApplicationService(core.engine)
    return core, *await completed(core, payload, account=account)


async def completed(core, payload, *, account=None):
    name = payload.partition(":")[0].rpartition("/")[2]
    transfer = await core.engine.submit((TransferRequest("ledger", payload, name=name),),
                                        **({"demand": SubmissionDemand(account)} if account else {}))
    await core.engine.tick()
    artifact = await artifact_of(core, transfer.id)
    if payload.endswith(":collection"):
        core.executor.finish_collection(artifact.execution, artifact.target)
    else:
        core.executor.finish_file(artifact.execution, artifact.target)
        core.executor.job_for(artifact.execution).materialization = MaterializationResult(MaterializationKind.FILE, (
            MaterializedEntry(Path(artifact.target).relative_to(core.root).as_posix(), 4),))
    for _ in range(3):
        await core.engine.tick()
    assert (await core.repository.get(transfer.id)).state == TransferState.COMPLETED
    return transfer.id, artifact, Path(artifact.target)


def acting(role, account="someone"):
    return SimpleNamespace(state=SimpleNamespace(principal=Principal(account_id=account, role=role.value)))


async def execute(sql, *values):
    async with database.get_db() as db:
        await db.execute(sql, values)
        await db.commit()


async def journal(transfer_id):
    async with database.get_db() as db:
        rows = await db.fetchall("SELECT event_type,severity,detail FROM event_journal WHERE transfer_id=? "
                                 "AND event_type LIKE 'transfer.files_%'", (transfer_id,))
    return [(row["event_type"], row["severity"]) for row in rows]


async def reason(artifact):
    async with database.get_db() as db:
        row = await db.fetchone("SELECT cleanup_error FROM execution_attempts WHERE id=?",
                                (artifact.execution.attempt_id,))
    return row["cleanup_error"] or ""


async def test_only_an_explicit_choice_deletes_completed_files(tmp_path, monkeypatch):
    core, kept, _artifact, kept_file = await world(tmp_path, monkeypatch)
    gone, _artifact, gone_file = await completed(core, "other.bin")
    unrelated = core.root / "unrelated.bin"
    unrelated.write_bytes(b"mine")
    assert await core.application.delete(kept) == {"ok": True}                 # an older caller's exact answer
    assert await core.application.delete(gone, remote=False, files=True) == {
        "ok": True, "files": {**NOTHING, "deleted": 1}}
    for _ in range(3):
        core.now[0] += 1000
        await core.engine.tick()
    assert kept_file.read_bytes() == b"done" and not gone_file.exists() and unrelated.read_bytes() == b"mine"
    assert await journal(gone) == [("transfer.files_deleted", "info")] and await journal(kept) == []
    async with database.get_db() as db:                                        # the two choices are separate facts
        assert (await db.fetchone("SELECT delete_remote FROM torrents WHERE id=?", (gone,)))["delete_remote"] == 0


@pytest.mark.native_deletion
async def test_a_collection_loses_its_recorded_files_and_nothing_beside_them(tmp_path, monkeypatch):
    core, first, _artifact, folder = await world(tmp_path, monkeypatch, "bundle:collection")
    second, _artifact, clean = await completed(core, "clean:collection")
    count = len(core.executor.collection_files)
    assert count > 1
    (folder / "nested" / "subtitle.srt").write_text("added by the operator")
    # Counted in files, as the person is told, not in downloads.
    assert (await core.application.delete(first, files=True))["files"] == {**NOTHING, "deleted": count}
    assert [item.relative_to(folder).as_posix() for item in folder.rglob("*") if item.is_file()] == ["nested/subtitle.srt"]
    assert (await core.application.delete(second, files=True))["files"] == {**NOTHING, "deleted": count}
    assert not clean.exists() and core.root.is_dir()


class Interrupted(RuntimeError):
    """The process stops here."""


def disk(monkeypatch, call, act, *, after=False):
    """POSIX: ``act(name)`` at each descriptor-relative ``os.<call>`` of a removal,
    before or after it happens: the disk's own seam, whatever the code above
    it is called."""
    real = getattr(os, call)

    def wrapped(name, *args, **kwargs):
        ours = any(kwargs.get(key) is not None for key in ("dir_fd", "src_dir_fd")) and (
            call not in ("mkdir", "rmdir") or str(name).startswith(".downloadpulse-delete-"))
        if ours and not after:
            act(str(name))
        result = real(name, *args, **kwargs)
        if ours and after:
            act(str(name))
        return result

    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, wrapped})
    monkeypatch.setattr(os, call, wrapped)


def failing(monkeypatch, names):
    """The storage will not let go of ``names``, on the seam each platform
    removes a file through: POSIX moves it by name, Windows deletes it by handle."""
    if os.name == "nt":
        real = filesystem._remove_recorded_file_windows
        monkeypatch.setattr(filesystem, "_remove_recorded_file_windows", lambda base, parts, **recorded: (
            filesystem.FILE_FAILED if parts[-1] in names else real(base, parts, **recorded)))
        return

    def act(name):
        if name in names:
            raise OSError(5, "synthetic storage failure")
    disk(monkeypatch, "rename", act)


def stop(_name):
    raise Interrupted


async def collection(tmp_path, monkeypatch, count):
    core = await ledger_core(tmp_path, monkeypatch)
    core.application = ApplicationService(core.engine)
    core.executor.collection_files = {f"part{number}": b"done" for number in range(count)}
    transfer, _artifact, folder = await completed(core, "bundle:collection")
    return core, transfer, folder


async def again(core):
    core.now[0] += 1000
    await core.engine._delete_payload_pending()


@pytest.mark.native_deletion
async def test_each_file_of_a_collection_keeps_its_own_outcome_across_retries_and_reused_paths(tmp_path, monkeypatch):
    """A deleted file's path is used again while ANOTHER file disappears by
    itself: totals cannot tell that from a deleted file that stayed away."""
    core, transfer, folder = await collection(tmp_path, monkeypatch, 5)
    (folder / "part0").unlink()                                                  # moved away by the operator
    (folder / "part1").write_bytes(b"edited by the operator")
    stuck = {"part2", "part3"}
    failing(monkeypatch, stuck)
    answer = await core.application.delete(transfer, files=True)
    assert answer["files"] == {**NOTHING, "deleted": 1, "missing": 1, "kept": 1, "pending": 2}
    assert await journal(transfer) == []                                         # not ended yet
    (folder / "part4").write_bytes(b"somebody else's")                           # where the deleted file was
    (folder / "part2").unlink()                                                  # disappears by itself
    stuck.clear()
    await again(core)
    assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, "deleted": 2, "missing": 2, "kept": 1}
    assert {item.name: item.read_bytes() for item in folder.iterdir()} == {
        "part1": b"edited by the operator", "part4": b"somebody else's"}
    assert await journal(transfer) == [("transfer.files_kept", "warning")]
    async with database.get_db() as db:
        told = await db.fetchone("SELECT detail FROM event_journal WHERE event_type='transfer.files_kept'")
    assert told["detail"] == "2 deleted; 1 kept: not confirmed safe to delete; 2 no longer there"


if os.name != "nt":
    # The quarantine is POSIX's alone: Windows deletes through a handle of the file.
    @pytest.mark.native_deletion
    @pytest.mark.parametrize("call, after", [
        ("mkdir", True), ("rename", False), ("rename", True), ("unlink", False), ("unlink", True),
        ("rmdir", False), ("rmdir", True)])
    async def test_a_removal_interrupted_anywhere_is_finished_with_the_true_outcome(tmp_path, monkeypatch, call, after):
        core, transfer, folder = await collection(tmp_path, monkeypatch, 3)
        (folder / "part2").write_bytes(b"edited by the operator")
        await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
        with monkeypatch.context() as interrupted:
            disk(interrupted, call, stop, after=after)
            with pytest.raises(Interrupted):
                await core.engine._delete_payload_pending()
        await again(core)
        assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, "deleted": 2, "kept": 1}
        left = {item.name: item for item in folder.iterdir()}
        assert left.pop("part2").read_bytes() == b"edited by the operator"
        if call == "mkdir":                                                      # created, never recorded: not claimed
            assert [list(item.iterdir()) for item in left.values()] == [[]]
        else:
            assert left == {}
        assert await journal(transfer) == [("transfer.files_kept", "warning")]

    async def test_a_directory_that_only_looks_like_the_quarantine_is_left_alone(tmp_path, monkeypatch):
        """Same user, same permissions, named after the very file: none of it
        says that this deletion made it."""
        core, transfer, folder = await collection(tmp_path, monkeypatch, 2)
        facts = (folder / "part0").stat()
        theirs = folder / f".downloadpulse-delete-{facts.st_dev}-{facts.st_ino}"
        theirs.mkdir(0o700)
        for name in ("file", "0"):
            (theirs / name).write_bytes(b"theirs")
        empty = folder / (".downloadpulse-delete-" + "a" * 32)
        empty.mkdir(0o700)
        assert (await core.application.delete(transfer, files=True))["files"] == {**NOTHING, "deleted": 2}
        assert {item.name: item.read_bytes() for item in theirs.iterdir()} == {"file": b"theirs", "0": b"theirs"}
        assert empty.is_dir() and {item.name for item in folder.iterdir()} == {theirs.name, empty.name}

    @pytest.mark.parametrize("content", [None, b"theirs"])
    async def test_a_directory_put_in_the_quarantines_place_is_left_alone(tmp_path, monkeypatch, content):
        """Interrupted with both files held; the quarantine is then moved away
        and another directory has its exact name, empty or not."""
        core, transfer, folder = await collection(tmp_path, monkeypatch, 2)
        await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
        with monkeypatch.context() as interrupted:
            disk(interrupted, "unlink", stop)
            with pytest.raises(Interrupted):
                await core.engine._delete_payload_pending()
        made = next(item for item in folder.iterdir() if item.name.startswith(".downloadpulse-delete-"))
        moved = made.rename(tmp_path / "moved")
        made.mkdir(0o700)
        for name in ("file", "0", "1") if content else ():
            (made / name).write_bytes(content)
        await again(core)
        assert sorted(item.read_bytes() for item in made.iterdir()) == ([content] * 3 if content else [])
        assert [item.read_bytes() for item in moved.iterdir()] == [b"done", b"done"]
        assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, "kept": 2}

    @pytest.mark.parametrize("since, expected", [
        ("nothing", {"deleted": 2}), ("edited", {"deleted": 1, "kept": 1}), ("needed", {"deleted": 1, "kept": 1}),
        ("quarantine_moved", {"kept": 2})])
    async def test_a_file_moved_but_not_yet_recorded_as_held_is_found_though_its_folder_is_gone(
            tmp_path, monkeypatch, since, expected):
        """Stopped after the move, before it is recorded; the file's own, now
        empty folder is then removed. The file is in the quarantine, not missing."""
        core = await ledger_core(tmp_path, monkeypatch)
        core.application = ApplicationService(core.engine)
        core.executor.collection_files = {"nested/part0": b"done", "part1": b"done"}
        transfer, _artifact, folder = await completed(core, "bundle:collection")
        other, _artifact, _path = await completed(core, "second.bin")
        await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
        with monkeypatch.context() as interrupted:
            disk(interrupted, "rename", lambda name: stop(name) if name == "part1" else None, after=True)
            with pytest.raises(Interrupted):
                await core.engine._delete_payload_pending()
        (folder / "nested").rmdir()
        made, = folder.iterdir()                                                 # both were moved, neither recorded so
        assert {item.name: item.read_bytes() for item in made.iterdir()} == {"0": b"done", "1": b"done"}
        kept = {}
        if since == "edited":                                                    # no longer the recorded file
            (made / "0").write_bytes(b"edited by the operator")
            kept = {"0": b"edited by the operator"}
        elif since == "needed":
            await execute("UPDATE download_files SET local_path=? WHERE torrent_id=?", str(folder / "nested" / "part0"), other)
            kept = {"0": b"done"}
        elif since == "quarantine_moved":
            made = made.rename(tmp_path / "moved")
            kept = {"0": b"done", "1": b"done"}
        await again(core)
        assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, **expected}
        if kept:                                                                 # whole, where it is: nothing to go back to
            assert {item.name: item.read_bytes() for item in made.iterdir()} == kept
        else:
            assert not folder.exists()

    async def test_files_held_when_another_transfer_needs_them_go_back(tmp_path, monkeypatch):
        """Permission is proven again after every interruption, not remembered."""
        core, transfer, folder = await collection(tmp_path, monkeypatch, 2)
        other, _artifact, _path = await completed(core, "second.bin")
        await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
        with monkeypatch.context() as interrupted:
            disk(interrupted, "unlink", stop)
            with pytest.raises(Interrupted):
                await core.engine._delete_payload_pending()
        await execute("UPDATE download_files SET local_path=? WHERE torrent_id=?", str(folder / "part0"), other)
        await again(core)
        assert {item.name: item.read_bytes() for item in folder.iterdir()} == {"part0": b"done"}
        assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, "deleted": 1, "kept": 1}


@pytest.mark.parametrize("case, why", [
    ("replaced", "changed"), ("resized", "changed"),
    ("symlink", "refused" if os.name == "nt" else "changed"), ("linked_folder", "refused"),
    ("escape", "refused"), ("unowned", "ownership_unproven"), ("newer_writer", "ownership_unproven"),
    ("other_transfer", "refused"), ("consolidated", "shared")])
async def test_a_file_that_is_not_provably_this_downloads_own_is_kept(tmp_path, monkeypatch, case, why):
    core, transfer, artifact, path = await world(tmp_path, monkeypatch, "sub/movie.bin")
    outside = tmp_path / "outside"
    outside.mkdir()
    survivor = path
    if case == "replaced":
        other = path.with_name("incoming")
        other.write_bytes(b"done")                                              # same name, same size, another file
        other.replace(path)
    elif case == "resized":
        path.write_bytes(b"edited by the operator")
    elif case == "symlink":
        survivor = path.rename(outside / "movie.bin")
        path.symlink_to(survivor)
    elif case == "linked_folder":
        shutil.move(str(path.parent), str(outside / "sub"))
        path.parent.symlink_to(outside / "sub", target_is_directory=True)
        survivor = outside / "sub" / "movie.bin"
    elif case == "escape":
        survivor = path.rename(outside / "movie.bin")
        escaping = str(path.parent / ".." / ".." / ".." / "outside" / "movie.bin")
        await execute("UPDATE download_files SET local_path=? WHERE id=?", escaping, artifact.id)
        await execute("UPDATE artifact_material_state SET destination=? WHERE artifact_id=?", escaping, artifact.id)
    elif case == "unowned":
        await execute("UPDATE execution_attempts SET material_owner_attempt_id=NULL WHERE artifact_id=?", artifact.id)
    elif case == "newer_writer":
        await execute("INSERT INTO execution_attempts(id,transfer_id,artifact_id,executor_id,handle,state,authorized) "
                      "SELECT 'newer',transfer_id,artifact_id,executor_id,handle,'failed',0 FROM execution_attempts "
                      "WHERE artifact_id=?", artifact.id)
    else:
        other, _artifact, _path = await completed(core, "second.bin")
        if case == "other_transfer":                                            # it holds material at that very path
            await execute("UPDATE download_files SET local_path=? WHERE torrent_id=?", str(path), other)
        else:
            await execute("INSERT INTO artifact_consolidations(contributing_artifact_id,source_transfer_id,"
                          "source_request_id,canonical_artifact_id) SELECT f.id,f.torrent_id,f.request_id,? "
                          "FROM download_files f WHERE f.torrent_id=?", artifact.id, other)
    before = survivor.read_bytes()
    answer = await core.application.delete(transfer, files=True)
    core.now[0] += 1000
    await core.engine.tick()
    assert survivor.read_bytes() == before and os.path.lexists(path) is (case != "escape")
    assert answer["files"] == {**NOTHING, "kept": 1} and f'"{why}"' in await reason(artifact)
    assert await journal(transfer) == [("transfer.files_kept", "warning")]
    assert (await core.repository.get(transfer)).state == TransferState.DELETED  # the transfer is gone; its file is not


async def test_a_file_already_moved_away_is_reported_missing_never_deleted(tmp_path, monkeypatch):
    core, transfer, _artifact, path = await world(tmp_path, monkeypatch)
    library = tmp_path / "library.bin"
    path.rename(library)
    assert (await core.application.delete(transfer, files=True))["files"] == {**NOTHING, "missing": 1}
    assert library.read_bytes() == b"done" and await journal(transfer) == [("transfer.files_missing", "info")]


@pytest.mark.native_deletion
async def test_an_active_writer_or_failing_storage_is_waited_for_and_the_retries_end(tmp_path, monkeypatch):
    core, transfer, artifact, path = await world(tmp_path, monkeypatch)
    await execute("INSERT INTO execution_attempts(id,transfer_id,artifact_id,executor_id,handle,state,authorized) "
                  "SELECT 'writing',transfer_id,artifact_id,executor_id,handle,'running',1 FROM execution_attempts "
                  "WHERE artifact_id=?", artifact.id)
    await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
    await core.engine._delete_payload_pending()
    assert path.exists() and "writer_active" in await reason(artifact)
    await execute("DELETE FROM execution_attempts WHERE id='writing'")
    stuck = {path.name}
    failing(monkeypatch, stuck)
    for _ in range(core.engine.policy.max_attempts + 2):
        core.now[0] += 1000
        await core.engine._delete_payload_pending()
    counts = await core.repository.payload_deletion_counts(transfer)
    assert counts == {**NOTHING, "failed": 1} and path.exists()
    assert await journal(transfer) == [("transfer.files_kept", "error")]
    stuck.clear()
    core.now[0] += 1000
    await core.engine._delete_payload_pending()                                 # ended: never picked up again
    assert path.exists()


@pytest.mark.native_deletion
@pytest.mark.parametrize("consented", [True, False])
async def test_after_a_restart_only_recorded_consent_is_honored(tmp_path, monkeypatch, consented):
    """The process stops between the tombstone and the files."""
    core, transfer, _artifact, path = await world(tmp_path, monkeypatch)
    await core.repository.delete(transfer, remote=False, now=core.now[0], payload=consented)
    assert path.exists()
    # A second Delete of the deleted transfer neither adds nor withdraws consent.
    await core.repository.delete(transfer, remote=False, now=core.now[0], payload=not consented)
    restarted = core.engine.__class__(core.repository.__class__(), core.registry, download_root=str(core.root),
                                      policy=core.engine.policy, clock=lambda: core.now[0] + 60)
    await restarted.initialize()
    await restarted.reconcile_executions()
    await restarted.reconcile_executions()
    assert path.exists() is not consented
    assert await journal(transfer) == ([("transfer.files_deleted", "info")] if consented else [])


async def test_a_refused_delete_changes_nothing_and_leaves_no_consent(tmp_path, monkeypatch):
    core, transfer, _artifact, path = await world(tmp_path, monkeypatch, account="alice")
    with pytest.raises(DemandChanged):                                          # stale expected demand
        await core.application.delete(transfer, files=True, expected_demand=frozenset())
    for request in (acting(Role.USER, "bob"), acting(Role.READONLY, "alice"), acting(Role.INTEGRATION, "alice")):
        answer = await routes.bulk_action(routes.BulkAction(action="delete", ids=[transfer], delete_files=True),
                                          request, core.application)
        assert answer["results"] == [{"id": transfer, "outcome": "denied"}]
        with pytest.raises(Exception) as refused:
            await routes.delete_torrent(transfer, request, delete_files=True, application=core.application)
        assert refused.value.status_code == 403
    core.now[0] += 1000
    await core.engine.tick()
    assert path.read_bytes() == b"done" and await core.repository.payload_deletion_counts(transfer) == NOTHING
    assert (await core.repository.get(transfer)).state == TransferState.COMPLETED


@pytest.mark.parametrize("history", [
    "withdrawn", "disabled_account", "deleted_account", "legacy", "unrecorded", "consolidated", "consolidated_in_turn",
    "contributed", "unverified", "unverified_retried_by_bob",
    "own", "own_merged"])
async def test_a_users_file_deletion_needs_every_request_ever_recorded_for_the_files(tmp_path, monkeypatch, history):
    """AUDIT-1.0.19 A-1. Bob may remove a finished download nobody still asks
    for, but its files go only where nobody else ever asked for them, as far as
    the records can tell; a refusal leaves the download and the files."""
    from auth.permissions import transfer_access

    submitter = "alice" if history in {"withdrawn", "disabled_account", "deleted_account"} else "bob"
    core, transfer, artifact, path = await world(tmp_path, monkeypatch, account=submitter)
    await execute("UPDATE transfer_demands SET withdrawn_at=1.0 WHERE transfer_id=?", transfer)

    async def consolidate(source, onto):
        await execute("INSERT INTO artifact_consolidations(contributing_artifact_id,source_transfer_id,"
                      "source_request_id,canonical_artifact_id) SELECT f.id,f.torrent_id,f.request_id,? "
                      "FROM download_files f WHERE f.torrent_id=?", onto, source)

    if history == "disabled_account":
        await execute("INSERT INTO accounts(id,role,origin,enabled,created_at,updated_at) "
                      "VALUES('alice','user','local',0,'2026-12-01','2026-12-01')")
    elif history == "deleted_account":                                          # its row is gone, its request is not
        await execute("UPDATE transfer_demands SET account_id='gone' WHERE transfer_id=?", transfer)
    elif history == "legacy":
        await execute("UPDATE transfer_demands SET account_id=NULL,origin='legacy' WHERE transfer_id=?", transfer)
    elif history == "unrecorded":
        await execute("DELETE FROM transfer_demands WHERE transfer_id=?", transfer)
    elif history.startswith("unverified"):                                      # settled onto it, never proven the same
        theirs, _artifact, _path = await completed(core, "second.bin", account="alice")
        await execute("UPDATE transfer_requests SET equivalence_disposition='unverified',"
                      "equivalence_target_artifact_id=?,state='materializing' WHERE transfer_id=?", artifact.id, theirs)
        if history == "unverified_retried_by_bob":                              # what an ordinary Retry does first
            assert await reopen_unverified_associations(theirs) == 1
            async with database.get_db() as db:
                assert await db.fetchone("SELECT 1 FROM transfer_requests WHERE equivalence_target_artifact_id IS NOT NULL") is None
            assert "file_association_ended" not in {event["kind"] for event in await core.repository.pending_events()}
    elif history in {"consolidated", "consolidated_in_turn", "contributed"}:
        middle, middle_artifact, _path = await completed(core, "second.bin", account="bob")
        source = middle
        if history != "consolidated":
            source, _artifact, _path = await completed(core, "third.bin", account="alice")
        await execute("UPDATE transfer_demands SET account_id='alice',withdrawn_at=1.0 WHERE transfer_id=?", source)
        if history == "contributed":
            async with database.get_db() as db:
                bound = await db.execute_returning_id(
                    "INSERT INTO canonical_candidate_bindings(canonical_artifact_id,candidate_id,provider_id,role,"
                    "candidate_order) VALUES(?,'their-source','ledger','alternate',99)", (artifact.id,))
                await db.execute(
                    "INSERT INTO canonical_candidate_origins(binding_id,contributing_artifact_id,"
                    "contributing_transfer_id,request_id,resolution_attempt_id,discovered_candidate_id) "
                    "SELECT ?,f.id,f.torrent_id,f.request_id,a.id,'theirs' FROM download_files f "
                    "JOIN resolution_attempts a ON a.request_id=f.request_id WHERE f.torrent_id=? LIMIT 1",
                    (bound, source))
                await db.commit()
        else:
            await consolidate(middle, artifact.id)
            if history == "consolidated_in_turn":
                await consolidate(source, middle_artifact.id)
    elif history == "own_merged":                                               # bob's earlier account, merged into his
        for account, into in (("bob", None), ("bobs-old", "bob")):
            await execute("INSERT INTO accounts(id,role,origin,created_at,updated_at,merged_into) "
                          "VALUES(?,'user','local','2026-12-01','2026-12-01',?)", account, into)
        await execute("UPDATE transfer_demands SET account_id='bobs-old' WHERE transfer_id=?", transfer)
    allowed = history.startswith("own")
    bob = acting(Role.USER, "bob")

    offered = (await transfer_access(bob.state.principal, core.repository, [transfer]))[transfer]
    assert (offered["destroy"], offered["delete_files"]) == (True, allowed)
    for role in (Role.READONLY, Role.INTEGRATION):
        assert (await transfer_access(acting(role, "bob").state.principal, core.repository, [transfer]))[
            transfer]["delete_files"] is False
    if allowed:
        answer = await routes.delete_torrent(transfer, bob, delete_files=True, application=core.application)
        assert answer["files"] == {**NOTHING, "deleted": 1} and not path.exists()
        return
    with pytest.raises(Exception) as refused:
        await routes.delete_torrent(transfer, bob, delete_files=True, application=core.application)
    assert (refused.value.status_code, refused.value.code) == (403, "transfer.files_requested_by_other")
    bulk = await routes.bulk_action(routes.BulkAction(action="delete", ids=[transfer], delete_files=True), bob,
                                    core.application)
    assert bulk["results"] == [{"id": transfer, "outcome": "denied"}]
    core.now[0] += 1000
    await core.engine.tick()
    assert path.read_bytes() == b"done" and await core.repository.payload_deletion_counts(transfer) == NOTHING
    assert (await core.repository.get(transfer)).state == TransferState.COMPLETED
    # The download itself Bob may still remove, as ever; an Admin may remove the files.
    if history == "withdrawn":
        await routes.delete_torrent(transfer, bob, application=core.application)
        assert (await core.repository.get(transfer)).state == TransferState.DELETED and path.read_bytes() == b"done"
    else:
        answer = await routes.delete_torrent(transfer, acting(Role.ADMIN, "boss"), delete_files=True,
                                             application=core.application)
        # Another download's too: kept, as ever -- also while that is unproven (A-M1), not once it has ended.
        shared = history.startswith("consolidated") or history == "unverified"
        assert answer["files"] == {**NOTHING, "kept" if shared else "deleted": 1} and path.exists() is shared


@pytest.mark.native_deletion
@pytest.mark.parametrize("bundle", [False, True])
@pytest.mark.parametrize("theirs_is", ["associated", "associated_meanwhile", "associated_through_a_merged_file", "deleted"])
async def test_a_file_another_download_may_be_is_kept_whoever_deletes(tmp_path, monkeypatch, theirs_is, bundle):
    """AUDIT-1.0.19 A-M1. An association without a proof keeps the file as a
    proven one does, for as long as the other download is there -- and stays
    the unproven association it was."""
    core, transfer, artifact, path = await world(tmp_path, monkeypatch, "bundle:collection" if bundle else "movie.bin")
    theirs, _artifact, other = await completed(core, "second.bin")
    count = len(core.executor.collection_files) if bundle else 1
    target = artifact.id
    if theirs_is == "associated_through_a_merged_file":                         # what ``converge`` leaves of it
        merged, merged_artifact, _path = await completed(core, "third.bin")
        target = merged_artifact.id
        await execute("UPDATE download_files SET status='duplicate',mirror_state='standby',mirror_group_id=?,"
                      "execution_attempt_id=NULL WHERE id=?", artifact.id, target)
        await core.application.delete(merged)

    async def associate():
        await execute("UPDATE transfer_requests SET equivalence_disposition='unverified',"
                      "equivalence_target_artifact_id=?,state='materializing' WHERE transfer_id=?", target, theirs)

    async def association():
        async with database.get_db() as db:
            return [tuple(row.values()) for row in await db.fetchall(
                "SELECT state,equivalence_disposition,equivalence_target_artifact_id FROM transfer_requests "
                "WHERE transfer_id=?", (theirs,))], await db.fetchall("SELECT * FROM artifact_consolidations")

    before = sorted(item for item in path.rglob("*")) if bundle else path.read_bytes()
    if theirs_is == "associated_meanwhile":                                     # after the tombstone, before the files
        await core.repository.delete(transfer, remote=False, now=core.now[0], payload=True)
        await associate()
        await core.engine._delete_payload_pending()
    else:
        await associate()
        if theirs_is == "deleted":
            await core.application.delete(theirs)
        await core.application.delete(transfer, remote=False, files=True)
    kept = theirs_is != "deleted"
    assert await core.repository.payload_deletion_counts(transfer) == {**NOTHING, "kept" if kept else "deleted": count}
    if kept:
        core.now[0] += 1000
        await core.engine._delete_payload_pending()                             # decided: never tried again
        assert (sorted(item for item in path.rglob("*")) if bundle else path.read_bytes()) == before
        assert "shared" in await reason(artifact)
        assert await association() == ([("materializing", "unverified", target)], [])
    else:
        assert not path.exists()
    assert other.exists()


@pytest.mark.parametrize("bulk", [False, True])
async def test_a_request_recorded_after_authorization_keeps_the_files_even_if_withdrawn_again(
        tmp_path, monkeypatch, bulk):
    """The deleting transaction reads the claims again: outstanding demand alone
    would not show a request that came and went in between."""
    core, transfer, _artifact, path = await world(tmp_path, monkeypatch, account="bob")
    real = core.application.delete

    async def meanwhile(transfer_id, **options):
        await execute("INSERT INTO transfer_demands(id,transfer_id,account_id,origin,created_at,withdrawn_at) "
                      "VALUES('theirs',?,'alice','submission',1.0,2.0)", transfer_id)
        return await real(transfer_id, **options)

    monkeypatch.setattr(core.application, "delete", meanwhile)
    bob = acting(Role.USER, "bob")
    if bulk:
        answer = await routes.bulk_action(routes.BulkAction(action="delete", ids=[transfer], delete_files=True), bob,
                                          core.application)
        assert answer["results"] == [{"id": transfer, "outcome": "denied"}]
    else:
        with pytest.raises(DemandChanged):
            await routes.delete_torrent(transfer, bob, delete_files=True, application=core.application)
    assert path.read_bytes() == b"done" and await core.repository.payload_deletion_counts(transfer) == NOTHING
    assert (await core.repository.get(transfer)).state == TransferState.COMPLETED


async def test_a_bulk_delete_answers_for_each_transfer(tmp_path, monkeypatch):
    core, mine, _artifact, path = await world(tmp_path, monkeypatch, account="alice")
    changed, _artifact, other = await completed(core, "changed.bin", account="alice")
    theirs, _artifact, foreign = await completed(core, "theirs.bin", account="bob")
    other.write_bytes(b"edited by the operator")
    answer = await routes.bulk_action(
        routes.BulkAction(action="delete", ids=[mine, changed, theirs], delete_files=True),
        acting(Role.USER, "alice"), core.application)
    assert answer["results"] == [
        {"id": mine, "outcome": "applied", "files": {**NOTHING, "deleted": 1}},
        {"id": changed, "outcome": "applied", "files": {**NOTHING, "kept": 1}},
        {"id": theirs, "outcome": "denied"}]
    assert not path.exists() and other.exists() and foreign.exists()
    for value in ("true", 1, None):                                             # consent is a JSON true, nothing like it
        with pytest.raises(ValidationError):
            routes.BulkAction(action="delete", ids=[theirs], delete_files=value)


async def test_an_incomplete_download_is_reclaimed_as_before(tmp_path, monkeypatch):
    core = await ledger_core(tmp_path, monkeypatch)
    transfer = await submit_ledger(core, "partial.bin")
    artifact = await artifact_of(core, transfer.id)
    path = Path(artifact.target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0\0")
    core.executor.cancel_mode = "confirm"
    answer = await ApplicationService(core.engine).delete(transfer.id, files=True)
    assert answer["files"] == NOTHING and not path.exists()


async def lost_association(tmp_path, monkeypatch, *, lost_by="busy", name="movie.bin", account="alice",
                           consolidated="2026-12-01 10:00:00", live=False):
    """AUDIT-1.0.20 R1-D3. Bob's finished file; Alice's request settled onto it without a proof under 1.0.18,
    which let go of the association without a trace, as each of its ways did; then the upgrade. ``live``: her
    transfer had another file to fetch, so it was never settled as consolidated and no event says so."""
    core, mine, artifact, path = await world(tmp_path, monkeypatch, account="bob")
    extra = (TransferRequest("ledger", "extra.bin", name="extra.bin"),) if live else ()
    theirs = (await core.engine.submit((TransferRequest("ledger", "elsewhere", name=name), *extra),
                                       demand=SubmissionDemand(account))).id
    await execute(f"DROP TRIGGER {database.ASSOCIATION_ENDED_TRIGGER_NAME}")
    await execute("UPDATE transfer_requests SET equivalence_disposition='unverified',equivalence_reason='timeout',"
                  "equivalence_target_artifact_id=?,equivalence_retry_count=2,retry_at=1,state='materializing' "
                  "WHERE transfer_id=? AND ordinal=0", artifact.id, theirs)
    if not live:
        await execute("UPDATE torrents SET status='consolidated' WHERE id=?", theirs)
        await execute("INSERT INTO application_events(transfer_id,kind,created_at) VALUES(?,'consolidated',?)",
                      theirs, consolidated)
    if lost_by.startswith("busy"):                                                       # 1.0.18 ``_schedule_proof_retry``, verbatim
        await execute("UPDATE transfer_requests SET equivalence_reason=?,equivalence_disposition='pending',"
                      "equivalence_target_artifact_id=NULL,retry_at=? WHERE transfer_id=? AND state='materializing'",
                      "remote_capacity", 5.0, theirs)
        if lost_by.startswith("busy_then_failed") or lost_by == "busy_then_rerouted":   # its route had resolved
            await execute("INSERT INTO resolution_attempts(id,request_id,provider_id,state,result) "
                          "SELECT 'theirs',id,'ledger-lab','succeeded',? FROM transfer_requests "
                          "WHERE transfer_id=? AND ordinal=0", '{"candidates":[{"name":"movie.bin"}]}', theirs)
            await execute("INSERT INTO route_attempt_provenance(resolution_attempt_id,transfer_id,request_id,ordinal,operation,"
                          "candidate_summary,outcome) SELECT 'theirs',transfer_id,id,1,'resolve',?,'resolved' "
                          "FROM transfer_requests WHERE transfer_id=? AND ordinal=0", '[{"candidate_id":"theirs"}]', theirs)
            await execute("UPDATE transfer_requests SET state='failed' WHERE transfer_id=? AND ordinal=0", theirs)
        if lost_by == "busy_then_rerouted":                                     # what a change of provider writes
            await execute("UPDATE resolution_attempts SET state='released' WHERE id='theirs'")
            await execute("UPDATE route_attempt_provenance SET outcome='superseded' WHERE resolution_attempt_id='theirs'")
            await execute("UPDATE transfer_requests SET state='pending' WHERE transfer_id=? AND ordinal=0", theirs)
    else:                                                                       # an ordinary Retry's first step
        assert await reopen_unverified_associations(theirs) == 1
    if lost_by.endswith("then_removed"):
        await core.application.delete(theirs)
    async with database.get_db() as db:                                         # a database the 1.0.12 migration declared current
        await db.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY,"
                         "applied_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
        await db.execute("DELETE FROM schema_migrations WHERE version=?", (database.LOOKUP_INDEX_STEP,))
        await db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(?)", (database.MIGRATION_MARKER,))
        await db.commit()
    await database.init_db()
    async with database.get_db() as db:
        assert await db.fetchone("SELECT 1 FROM schema_migrations WHERE version=?", (database.LOOKUP_INDEX_STEP,))
        assert not await db.fetchone("SELECT 1 FROM transfer_requests WHERE equivalence_target_artifact_id IS NOT NULL")
    if lost_by == "busy_then_failed_then_retried":                              # her own Retry, and her link is dead
        resolve = core.provider.resolve

        async def dead(request):
            if str(request.payload) == "elsewhere":
                raise TransferError(NormalizedError(Domain.RESOLUTION, Category.SOURCE_NOT_FOUND, Stage.RESOLUTION))
            return await resolve(request)

        monkeypatch.setattr(core.provider, "resolve", dead)
        assert await core.engine.retry(theirs)
        for _ in range(4):
            core.now[0] += 100
            await core.engine.tick()
        async with database.get_db() as db:
            outcomes = [row["outcome"] for row in await db.fetchall(
                "SELECT p.outcome FROM route_attempt_provenance p JOIN transfer_requests r ON r.id=p.request_id "
                "WHERE r.transfer_id=? AND r.ordinal=0 AND r.state='failed'", (theirs,))]
        assert len(outcomes) > 1 and "resolved" not in outcomes
    return core, mine, theirs, artifact, path


async def recorded():
    async with database.get_db() as db:
        return [await db.fetchall(f"SELECT * FROM {table} ORDER BY rowid") for table in (
            "transfer_requests", "artifact_consolidations", "transfer_demands", "application_events")]


async def users_deletion(core, transfer, account="bob"):
    """What a User is offered, and what the deletion answers: its refusal's code, or its files."""
    from auth.permissions import transfer_access

    person = acting(Role.USER, account)
    offered = (await transfer_access(person.state.principal, core.repository, [transfer]))[transfer]["delete_files"]
    try:
        return offered, (await routes.delete_torrent(transfer, person, delete_files=True, application=core.application))["files"]
    except Exception as refused:                                                # noqa: BLE001 -- any refusal, by its code
        return offered, refused.code


@pytest.mark.parametrize("lost_by, live", [
    ("busy", False), ("retried", False), ("retried_then_removed", False),
    ("busy", True), ("busy_then_removed", True), ("busy_then_failed", True),
    ("busy_then_failed_then_retried", True), ("busy_then_rerouted", True)])
async def test_a_file_an_association_lost_before_1_0_19_may_have_been_with_is_not_a_users_to_delete(
        tmp_path, monkeypatch, lost_by, live):
    core, mine, _theirs, _artifact, path = await lost_association(
        tmp_path, monkeypatch, lost_by=lost_by, live=live,
        name="other.bin" if lost_by == "busy_then_rerouted" else "movie.bin")    # there only its route's answer has the name
    before = await recorded()
    offered, answer = await users_deletion(core, mine)
    assert offered is False and isinstance(answer, str) and path.read_bytes() == b"done"
    assert await recorded() == before                                           # kept for what it may be; nothing is made up
    await routes.delete_torrent(mine, acting(Role.USER, "bob"), application=core.application)
    assert (await core.repository.get(mine)).state == TransferState.DELETED and path.read_bytes() == b"done"


@pytest.mark.native_deletion
@pytest.mark.parametrize("lost_by, live, kept", [
    ("busy", False, True), ("retried", False, True), ("retried_then_removed", False, False),
    ("busy", True, True), ("busy_then_removed", True, False)])
async def test_an_admin_keeps_such_a_file_only_while_the_other_download_is_there(
        tmp_path, monkeypatch, lost_by, live, kept):
    """As for an association that is recorded (above): ended, it holds an Admin back no longer."""
    core, mine, _theirs, artifact, path = await lost_association(tmp_path, monkeypatch, lost_by=lost_by, live=live)
    files = (await routes.delete_torrent(mine, acting(Role.ADMIN, "boss"), delete_files=True,
                                         application=core.application))["files"]
    assert files == {**NOTHING, "kept" if kept else "deleted": 1} and path.exists() is kept
    assert ("shared" in await reason(artifact)) is kept


@pytest.mark.native_deletion
@pytest.mark.parametrize("why", ["another_name", "own_account", "added_since", "live_added_since",
                                 "live_never_resolved", "proven_distinct", "consolidated_elsewhere"])
async def test_a_lost_association_that_cannot_be_with_the_file_holds_nobody_back(tmp_path, monkeypatch, why):
    core, mine, theirs, _artifact, path = await lost_association(
        tmp_path, monkeypatch, name="other.bin" if why == "another_name" else "Movie.bin",
        account="bob" if why == "own_account" else "alice",
        consolidated="2099-01-01 00:00:00" if why == "added_since" else "2026-12-01 10:00:00", live=why.startswith("live"))
    if why.endswith("added_since"):                                             # after the recording began: nothing of it is lost
        await execute("UPDATE torrents SET created_at='2099-01-01 00:00:00' WHERE id=?", theirs)
    elif why == "live_never_resolved":                                          # a dead link was never with any file
        await execute("INSERT INTO resolution_attempts(id,request_id,provider_id,state) "
                      "SELECT 'theirs',id,'ledger-lab','failed' FROM transfer_requests WHERE transfer_id=? AND ordinal=0", theirs)
        await execute("INSERT INTO route_attempt_provenance(resolution_attempt_id,transfer_id,request_id,ordinal,operation,outcome) "
                      "SELECT 'theirs',transfer_id,id,1,'resolve','failed' FROM transfer_requests "
                      "WHERE transfer_id=? AND ordinal=0", theirs)
        await execute("UPDATE transfer_requests SET state='failed' WHERE transfer_id=?", theirs)
    if why == "proven_distinct":
        await execute("UPDATE transfer_requests SET equivalence_disposition='independent' WHERE transfer_id=?", theirs)
    elif why == "consolidated_elsewhere":                                       # onto another file, which is recorded
        other, other_artifact, _path = await completed(core, "third.bin")
        await execute("INSERT INTO artifact_consolidations(contributing_artifact_id,source_transfer_id,source_request_id,"
                      "canonical_artifact_id) SELECT ?,transfer_id,id,? FROM transfer_requests WHERE transfer_id=?",
                      other_artifact.id, other_artifact.id, theirs)
    if why == "own_account":                                                    # still there: kept as any other download's
        await core.application.delete(theirs)
    assert await users_deletion(core, mine) == (True, {**NOTHING, "deleted": 1})
    assert not path.exists()


@pytest.mark.native_deletion
async def test_only_the_file_of_that_name_is_kept_and_its_neighbours_go(tmp_path, monkeypatch):
    core, _mine, theirs, _artifact, _path = await lost_association(tmp_path, monkeypatch, name="b.bin")
    pair = await core.engine.submit((TransferRequest("ledger", "a.bin", name="a.bin"),
                                     TransferRequest("ledger", "b.bin", name="b.bin")))
    await core.engine.tick()
    for item in await core.repository.artifacts(pair.id):
        core.executor.finish_file(item.execution, item.target)
        core.executor.job_for(item.execution).materialization = MaterializationResult(MaterializationKind.FILE, (
            MaterializedEntry(Path(item.target).relative_to(core.root).as_posix(), 4),))
    for _ in range(3):
        await core.engine.tick()
    files = {Path(item.target).name: Path(item.target) for item in await core.repository.artifacts(pair.id)}
    assert (await core.application.delete(pair.id, files=True))["files"] == {**NOTHING, "deleted": 1, "kept": 1}
    assert files["b.bin"].exists() and not files["a.bin"].exists()
    assert (await core.repository.get(theirs)).state == TransferState.CONSOLIDATED
