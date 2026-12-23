"""Destination and local-possession policy independent of transfer mechanisms.

This module is the ONE materialization verification and cleanup owner. A FILE
plan is verified by the hardened single-file path below; a COLLECTION plan by
the collection branch of the same owner. Nothing here knows which executor
produced the material. It also owns the read-only observation of material
(``observe_path``/``observe_material``), which reports what is on disk without
touching it.
"""
from __future__ import annotations

import asyncio
import ctypes
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
import sys
from typing import Callable

from core.settings_constraints import native_absolute, path_within, windows_reserved_name
from transfers.errors import Category, Domain, NormalizedError, Retryability, Stage, TransferError
from transfers.models import (
    ExecutionFootprint, IntegrityMetadata, MaterializationKind, MaterializationPlan, MaterializationResult,
    MaterializedEntry, SizeKnowledge,
)
from transfers.size_evidence import SizeEvidenceKind, classify_size_evidence

# Windows has neither ``O_NOFOLLOW`` nor descriptor-relative operations, and
# ``is_symlink`` is False for a junction there. The link and no-follow
# guarantees of this module hold on Windows through its native equivalents
# (a reparse-point-refusing open, handle-relative removal: the Windows
# branches below, over the kernel32/ntdll/advapi32 calls declared at the end
# of this module). On every other platform this is False and none of that
# code runs.
_WINDOWS = os.name == "nt"
if _WINDOWS:
    import msvcrt
    from ctypes import wintypes
# ``st_reparse_tag`` of a junction (or volume mount point), which ``lstat``
# reports as a plain directory on Windows. ``stat`` names it only on Windows.
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def safe_name(value: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value))[:200].strip().lstrip(".") or "download"
    if _WINDOWS:
        # Windows drops a trailing dot or space and opens ``NUL``, ``con.txt``
        # ... as devices: the bytes would land in another file or nowhere.
        name = name.rstrip(". ") or "download"
        if windows_reserved_name(name):
            name = f"_{name}"
    return name


def is_link(path: Path) -> bool:
    """A symlink, or on Windows also a junction (``is_symlink`` is False for
    one): an entry that is never followed, traversed or removed as what it
    points at. On POSIX exactly ``is_symlink``."""
    return path.is_symlink() or path.is_junction()


def _is_link_info(info: os.stat_result) -> bool:
    """``is_link`` for an ``lstat`` result already in hand."""
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT


def open_no_follow(path, flags: int, mode: int = 0o600) -> int:
    """``os.open`` that never follows a link at the final component and fails
    with ``ELOOP`` instead (``O_NOFOLLOW``). A file it creates is owner-only
    unless the caller names a wider ``mode``. On Windows a native open of the
    entry itself, refused when it is a reparse point (symlink, junction or
    any other) before anything is read, written or truncated, always binary,
    never inherited by a child process, and sharing read, write and delete
    with every other opener as a POSIX descriptor does."""
    if not _WINDOWS:
        return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), mode)
    path = os.fspath(path)
    access_mode = flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR)
    access = {os.O_RDONLY: _GENERIC_READ, os.O_WRONLY: _GENERIC_WRITE}.get(access_mode, _GENERIC_READ | _GENERIC_WRITE)
    if flags & os.O_CREAT:
        disposition = _CREATE_NEW if flags & os.O_EXCL else _OPEN_ALWAYS
    else:
        disposition = _OPEN_EXISTING
    # The entry itself (never a reparse point's target), directories too (as
    # ``os.open`` opens one on POSIX); not inheritable by children.
    handle = _kernel32.CreateFileW(path, access, _SHARE_ALL, None, disposition,
                                   _FLAG_OPEN_REPARSE_POINT | _FLAG_BACKUP_SEMANTICS, None)
    if handle is None or handle == _INVALID_HANDLE:
        raise _windows_error(ctypes.get_last_error(), path)
    try:
        fd = msvcrt.open_osfhandle(handle, access_mode | (flags & os.O_APPEND))
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise
    try:
        info = os.fstat(fd)
        if info.st_file_attributes & _ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "A link is never followed", path)
        if flags & os.O_TRUNC and stat.S_ISREG(info.st_mode):
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_at(fd: int, size: int, offset: int) -> bytes:
    """``os.pread`` where the platform has one; otherwise seek and read the
    same descriptor, which is equivalent because nothing else uses it."""
    pread = getattr(os, "pread", None)
    if pread is not None:
        return pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def validate_target(root: str, target: str) -> Path:
    path = Path(target)
    try:
        base, resolved = Path(root).resolve(), path.resolve()
        valid = path.is_absolute() and not is_link(path) and resolved != base and resolved.is_relative_to(base)
    except (OSError, RuntimeError):
        valid = False
    if not valid:
        raise TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, Stage.VERIFICATION))
    return path


def relative_destination(relative: str) -> PurePosixPath:
    """The coordinate a member path is materialized at beneath any root:
    every segment made safe (``safe_name``). Raises for a path that would
    leave the root. Two member paths share a destination exactly when these
    agree (case-insensitively, as fan-out compares them)."""
    raw = PurePosixPath(str(relative).replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts or not raw.parts:
        raise TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, Stage.CANDIDATE_PREPARATION))
    return PurePosixPath(*(safe_name(part) for part in raw.parts))


def destination(root: str, relative: str) -> Path:
    base = Path(root).resolve()
    path = base.joinpath(*relative_destination(relative).parts)
    return validate_target(root, str(path))


def directory_contains(path: Path) -> bool:
    try:
        with os.scandir(path.parent) as entries:
            return any(entry.name == path.name for entry in entries)
    except OSError:
        return False


def size_knowledge(
    reported_bytes: int, observed_total: int, *, recorded_bytes: int = 0, affirmative_zero: bool = False,
) -> tuple[SizeKnowledge, tuple[int, ...]]:
    """The one canonical projection of size evidence onto the three-state
    size-knowledge fact (DP 1.0.12 canonical lifecycle/recovery/completion
    rework, Section 3.3/5.2): ``SizeKnowledge.UNKNOWN``,
    ``SizeKnowledge.KNOWN_ZERO`` or ``SizeKnowledge.KNOWN_POSITIVE``, paired
    with the sizes a stable local payload may be verified against.

    How a provider-reported size, an executor-observed total and the
    artifact's recorded (bookkeeping) size relate is decided once, by
    ``transfers.size_evidence.classify_size_evidence`` -- no source is preferred
    here, and recorded bookkeeping never overrides a final total. The size tuple holds one size, or both
    asserted sizes for a bounded (compatible but unequal) conflict, which the
    stable local payload then decides between (``stable_material_size``). It is
    empty for ``UNKNOWN`` and for an incompatible conflict: callers must not
    verify against a size then, and never pick one of the conflicting numbers.

    ``0`` from either source is absence of size knowledge, never affirmative
    evidence of an intentionally empty payload (SIZE_UNKNOWN, distinct from
    SIZE_KNOWN(0)). ``affirmative_zero`` is the ONLY channel through which a
    caller may assert genuine known-zero evidence: a positive, explicit
    confirmation that a resource is intentionally zero bytes (e.g. an HTTP
    response that itself carried ``Content-Length: 0``), never merely the
    absence of a positive report. No provider or executor currently wired into
    this codebase produces that evidence -- every one of them resolves a
    reported size through a ``value or 0``-shaped fallback that cannot
    distinguish an explicitly reported zero from a missing/omitted field, so
    every real caller today passes ``affirmative_zero=False`` and can only ever
    observe UNKNOWN or KNOWN_POSITIVE. This is a factual limitation of the
    current evidence sources, not a policy choice to forbid zero-byte
    payloads: the parameter exists so a future provider/executor with a genuine
    affirmative-zero signal has one canonical place to report it. Do not set it
    from a default, an omitted header, or an executor's unknown-size report.
    """
    evidence = classify_size_evidence(reported_bytes, observed_total, recorded_bytes)
    if evidence.kind == SizeEvidenceKind.UNKNOWN:
        if affirmative_zero:
            return SizeKnowledge.KNOWN_ZERO, (0,)
        return SizeKnowledge.UNKNOWN, ()
    return SizeKnowledge.KNOWN_POSITIVE, evidence.verifiable_sizes


def _payload_admitted(target: Path, expected_size: int, sidecars, allow_empty: bool) -> bool:
    """The path-level admission of a recorded payload: a size the caller may
    expect, the entry itself present, and no native sidecar beside it."""
    return not (expected_size < 0 or (expected_size == 0 and not allow_empty) or not directory_contains(target)
                or any(directory_contains(Path(item)) for item in sidecars))


def _payload_descriptor_matches(info: os.stat_result, expected_size: int) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_size == expected_size


def open_payload(path: str, expected_size: int, sidecars=(), *, allow_empty=False):
    """Open a recorded FILE payload for reading under exactly the gate
    ``payload_matches`` verifies it with -- present, no sidecar, opened
    without following a symlink, a regular file of exactly ``expected_size``
    -- and return ``(descriptor, stat)``; ``None`` when it does not pass. The
    caller reads through ``read_payload`` and closes the descriptor; a read is
    trusted only while ``payload_unchanged`` still holds for it."""
    target = Path(path)
    if not _payload_admitted(target, expected_size, sidecars, allow_empty):
        return None
    descriptor = None
    try:
        descriptor = open_no_follow(target, os.O_RDONLY)
        info = os.fstat(descriptor)
        if not _payload_descriptor_matches(info, expected_size):
            os.close(descriptor)
            return None
        return descriptor, info
    except (OSError, ValueError):
        if descriptor is not None:
            os.close(descriptor)
        return None


def read_payload(descriptor: int, offset: int, count: int) -> bytes:
    """One bounded positioned read of a descriptor ``open_payload`` returned."""
    return _read_at(descriptor, int(count), int(offset))


def payload_unchanged(descriptor: int, before: os.stat_result) -> bool:
    """Whether the payload behind ``descriptor`` is still the file it was when
    opened (size, modification time, inode) -- the identity check
    ``payload_matches`` closes with."""
    try:
        after = os.fstat(descriptor)
    except OSError:
        return False
    return (before.st_size, before.st_mtime_ns, before.st_ino) == (after.st_size, after.st_mtime_ns, after.st_ino)


def payload_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    """The filesystem identity of an admitted payload (device, inode, size,
    modification time): equal identities name the same unchanged file."""
    return int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns)


def payload_matches(path: str, expected_size: int, sidecars=(), integrity: tuple[IntegrityMetadata, ...] = (), *, allow_empty=False) -> bool:
    target = Path(path)
    if not _payload_admitted(target, expected_size, sidecars, allow_empty):
        return False
    descriptor = None
    try:
        descriptor = open_no_follow(target, os.O_RDONLY)
        info = os.fstat(descriptor)
        if not _payload_descriptor_matches(info, expected_size):
            return False
        if expected_size and (len(_read_at(descriptor, 1, 0)) != 1 or len(_read_at(descriptor, 1, expected_size - 1)) != 1):
            return False
        for checksum in integrity:
            if checksum.algorithm not in {"sha256", "sha512", "sha1", "md5"}:
                return False
            digest = hashlib.new(checksum.algorithm, usedforsecurity=False)
            offset = 0
            while offset < expected_size:
                block = _read_at(descriptor, min(1024 * 1024, expected_size - offset), offset)
                if not block:
                    return False
                digest.update(block)
                offset += len(block)
            if digest.hexdigest().lower() != checksum.digest.lower():
                return False
        return payload_unchanged(descriptor, info)
    except (OSError, ValueError):
        return False
    finally:
        if descriptor is not None:
            os.close(descriptor)


async def stable_payload(path: str, expected_size: int, *, sidecars=(), integrity=(), delay=3.25, allow_empty=False) -> bool:
    if not await asyncio.to_thread(payload_matches, path, expected_size, sidecars, integrity, allow_empty=allow_empty):
        return False
    await asyncio.sleep(delay)
    return await asyncio.to_thread(payload_matches, path, expected_size, sidecars, integrity, allow_empty=allow_empty)


async def stable_material_size(
    path: str, reported_bytes: int, observed_total: int, *, recorded_bytes: int = 0, sidecars=(), integrity=(),
    delay=3.25, affirmative_zero=False,
) -> int | None:
    """The one canonical material-verification operation: the size the stable
    local payload proves, or ``None`` when nothing is verified.

    Provider-reported, executor-observed and recorded sizes are reconciled by
    ``size_knowledge``; no source is trusted over another. When the reported
    and observed sizes agree, or only one is known, that single size is
    verified; with no reported or observed size, the recorded size is. When they are
    unequal but compatible (a bounded conflict), the hardened stable-file
    verification decides which asserted size is real -- at most one can match
    the payload -- and that size is the accepted material size. An
    incompatible conflict, unknown size, and any integrity/sidecar/path/
    stability failure verify nothing. Every candidate size goes through the
    identical ``stable_payload`` checks (``O_NOFOLLOW``, regular file,
    first/last byte readability, sidecar exclusion, stable inode/mtime/size,
    strong integrity); a size that does not match the file fails fast before
    any hashing or stability delay.
    """
    knowledge, sizes = size_knowledge(
        reported_bytes, observed_total, recorded_bytes=recorded_bytes, affirmative_zero=affirmative_zero,
    )
    for size in sizes:
        if await stable_payload(path, size, sidecars=sidecars, integrity=integrity, delay=delay,
                                allow_empty=knowledge == SizeKnowledge.KNOWN_ZERO):
            return size
    return None


def retire_partial(root: str, target: str, sidecars=()) -> None:
    """Do not mix a failed candidate's partial bytes with an alternate source."""
    base = Path(root).resolve()
    paths = (target, *sidecars)
    for item in paths:
        path = Path(item)
        if is_link(path) or not path.resolve().is_relative_to(base):
            raise TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, Stage.CLEANUP))
    try:
        for item in paths:
            Path(item).unlink(missing_ok=True)
    except OSError as exc:
        raise TransferError(NormalizedError(Domain.LOCAL_RESOURCE, Category.LOCAL_CLEANUP_FAILED, Stage.CLEANUP,
                                            retryability=Retryability.AFTER_RESOURCE_CHANGE)) from exc


def _policy_violation(stage=Stage.VERIFICATION) -> TransferError:
    return TransferError(NormalizedError(Domain.SECURITY, Category.PATH_POLICY_VIOLATION, stage))


def materialization_plan(root: str, target: str, kind: MaterializationKind) -> MaterializationPlan:
    """Core output policy for one artifact: its durable target is the exact
    final file (FILE) or the dedicated collection directory (COLLECTION)."""
    if kind == MaterializationKind.COLLECTION:
        return MaterializationPlan(kind, str(target))
    return MaterializationPlan(MaterializationKind.FILE, str(Path(root).resolve()), str(target))


def _boundary(plan: MaterializationPlan) -> str:
    return plan.target if plan.kind == MaterializationKind.FILE else plan.root


def validate_plan(root: str, plan: MaterializationPlan, footprint: ExecutionFootprint) -> tuple[str, ...]:
    """Every path an execution may touch -- its material boundary and every
    declared native transient path -- lies inside download storage."""
    validate_target(root, _boundary(plan))
    transient = tuple(str(item) for item in (*footprint.transient_paths, *footprint.transient_trees))
    for item in transient:
        validate_target(root, item)
    return transient


def material_initially_absent(plan: MaterializationPlan, footprint: ExecutionFootprint) -> bool:
    """Observed at the final admission boundary: does the plan's material
    boundary, or any declared transient path, already hold anything? Present
    material pre-dates the execution and is never the execution's to retire.
    ``lexists`` so a dangling symlink still counts as present."""
    return not any(os.path.lexists(item) for item in (_boundary(plan), *footprint.transient_paths,
                                                     *footprint.transient_trees))


async def adoptable_material(plan: MaterializationPlan, footprint: ExecutionFootprint, expected_bytes: int,
                             integrity=(), *, delay=3.25) -> bool:
    """Pre-dispatch possession: an already stable FILE payload that STRONG
    integrity evidence verifies needs no execution. File length alone never
    proves possession (DownloadPulse material truth is the other proof, owned by
    the engine). A collection is never adopted without a verified execution
    result naming its members."""
    if plan.kind != MaterializationKind.FILE or not integrity:
        return False
    return await stable_payload(plan.target, expected_bytes,
                                sidecars=(*footprint.transient_paths, *footprint.transient_trees),
                                integrity=integrity, delay=delay)


@dataclass(frozen=True)
class VerifiedMaterialization:
    """Core-verified material: the normalized result to persist, the absolute
    final paths for post-processing, and the proven size fact."""
    result: MaterializationResult
    paths: tuple[str, ...]
    total_bytes: int
    size_knowledge: SizeKnowledge


def _relative(value) -> PurePosixPath | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    raw = PurePosixPath(value.replace("\\", "/"))
    parts = tuple(part for part in raw.parts if part != ".")
    if raw.is_absolute() or not parts or ".." in parts:
        return None
    return PurePosixPath(*parts)


def _regular_beneath(root: Path, relative: PurePosixPath) -> os.stat_result | None:
    """lstat every component: nothing on the way may be a symlink, and the
    final entry must be a regular file inside ``root``."""
    current = root
    try:
        for index, part in enumerate(relative.parts):
            current = current / part
            info = os.lstat(current)
            if _is_link_info(info):
                return None
            if index < len(relative.parts) - 1 and not stat.S_ISDIR(info.st_mode):
                return None
        return info if stat.S_ISREG(info.st_mode) else None
    except OSError:
        return None


def member_payload(root: str, relative: str) -> str | None:
    """The one member file of a COLLECTION an executor may report material
    for: a normalized relative path whose every component beneath ``root`` is
    a real directory and whose entry is a regular file (never a link).
    ``None`` refuses it -- nothing is flushed, committed or reconciled."""
    member = _relative(relative)
    if member is None or _regular_beneath(Path(root), member) is None:
        return None
    return str(Path(root).joinpath(*member.parts))


def _directory_beneath(root: Path, relative: PurePosixPath) -> bool:
    """``_regular_beneath`` for a folder: every component beneath ``root`` is
    a real directory (never a link). The empty path is ``root`` itself."""
    current = root
    try:
        for part in relative.parts:
            current = current / part
            info = os.lstat(current)
            if _is_link_info(info) or not stat.S_ISDIR(info.st_mode):
                return False
        return root.is_dir()
    except OSError:
        return False


def _beneath_root(bases: tuple[Path, ...], target: str) -> tuple[Path, PurePosixPath] | None:
    """The base and normalized relative path of an absolute ``target`` that
    lies beneath one of ``bases`` (the root as resolved, then as named), or
    ``None``: never a path that climbs out (``..``) or names the root itself."""
    if not isinstance(target, str) or not target or "\x00" in target:
        return None
    path = Path(target)
    if not path.is_absolute():
        return None
    for base in bases:
        try:
            relative = _relative(path.relative_to(base).as_posix())
        except ValueError:
            continue
        if relative is not None:
            return base, relative
    return None


def completed_location(root: str, targets, collection: str | None = None) -> tuple[str, bool] | None:
    """Where a completed download's material is on disk now, as ``(path,
    folder)``, or ``None``: the read-only material lookup Show in folder and
    the update download ask. ``targets`` are its completed artifacts' recorded
    targets; ``collection`` its collection folder (a name beneath ``root``).

    One file: that file (``folder`` false). Several: the collection folder,
    else the folder their present files share (the root itself included).
    Presence and containment are this module's own: a file is an existing
    regular file beneath ``root`` reached through real directories alone
    (``_regular_beneath``), a folder a real directory beneath it; a link at
    any component -- the entry or a parent -- is no location. The path named
    is beneath the root as resolved."""
    try:
        resolved = Path(root).resolve()
        named = Path(os.path.abspath(root))
    except (OSError, RuntimeError, ValueError):
        return None
    bases = (resolved,) if named == resolved else (resolved, named)
    targets = [target for target in targets if target]
    files: list[PurePosixPath] = []
    for target in targets:
        found = _beneath_root(bases, str(target))
        if found is not None and _regular_beneath(*found) is not None:
            files.append(found[1])
    if len(targets) == 1 and files:
        return str(resolved.joinpath(*files[0].parts)), False
    folder = _relative(collection) if collection else None
    if folder is not None and _directory_beneath(resolved, folder):
        return str(resolved.joinpath(*folder.parts)), True
    if files:
        shared = os.path.commonprefix([item.parent.parts for item in files])
        if _directory_beneath(resolved, PurePosixPath(*shared)):
            return str(resolved.joinpath(*shared)), True
    return None


def observe_path(path: str) -> dict:
    """What is at ``path`` NOW, observed without following, opening, creating
    or repairing anything: one ``lstat``. ``type`` is ``file``, ``directory``,
    ``symlink``, ``other``, ``missing`` or ``unavailable`` (the observation
    itself failed, so presence is unknown -- never reported as missing)."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return {"exists": False, "type": "missing"}
    except (OSError, ValueError) as exc:
        return {"exists": None, "type": "unavailable",
                "error": errno.errorcode.get(getattr(exc, "errno", None) or 0, type(exc).__name__)}
    mode = info.st_mode
    kind = ("file" if stat.S_ISREG(mode) else "directory" if stat.S_ISDIR(mode)
            else "symlink" if stat.S_ISLNK(mode) else "other")
    return {"exists": True, "type": kind, "bytes": info.st_size if kind == "file" else None,
            "modified_at": info.st_mtime, "filesystem_id": str(info.st_dev)}


@dataclass(frozen=True)
class PayloadFacts:
    """Observable physical facts about one FILE payload, for reconciliation of
    DownloadPulse material truth. Evidence only: nothing here ever makes a byte
    valid. ``available`` is False when the observation itself failed, which
    proves nothing either way. ``identity`` is ``"<st_dev>:<st_ino>"``;
    ``holes`` are unallocated ranges the filesystem reports inside the probed
    ranges."""
    available: bool
    exists: bool = False
    size: int = 0
    identity: str = ""
    holes: tuple[tuple[int, int], ...] = ()


def _holes(fd: int, size: int, probe) -> tuple[tuple[int, int], ...]:
    seek_hole = getattr(os, "SEEK_HOLE", None)
    seek_data = getattr(os, "SEEK_DATA", None)
    if seek_hole is None or seek_data is None:
        return ()
    found = []
    for start, end in probe:
        cursor, end = max(0, int(start)), min(int(end), size)
        while cursor < end:
            try:
                hole = os.lseek(fd, cursor, seek_hole)
            except OSError:
                return tuple(found)
            if hole >= end:
                break
            try:
                data = os.lseek(fd, hole, seek_data)
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    return tuple(found)
                data = size
            found.append((hole, min(data, end)))
            cursor = data
    return tuple(found)


def payload_facts(path: str, probe=()) -> PayloadFacts:
    """Observe a FILE payload without following a link or changing it."""
    try:
        fd = open_no_follow(path, os.O_RDONLY)
    except (FileNotFoundError, NotADirectoryError):
        return PayloadFacts(True, False)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            # A link where the payload belongs is not the payload.
            return PayloadFacts(True, False)
        return PayloadFacts(False)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return PayloadFacts(True, False)
        return PayloadFacts(True, True, info.st_size, f"{info.st_dev}:{info.st_ino}",
                            _holes(fd, info.st_size, probe))
    except OSError:
        return PayloadFacts(False)
    finally:
        os.close(fd)


def flush_payload(path: str) -> PayloadFacts | None:
    """The durability boundary of a checkpoint: flush everything already
    written to ``path`` to stable storage (``fsync`` covers the file's dirty
    data whichever descriptor wrote it) and report its facts. ``None`` when
    durability could not be established -- the caller then commits nothing.
    (Windows flushes only through a handle with write access, so there the
    payload is opened read-write; it is never written.)"""
    try:
        fd = open_no_follow(path, os.O_RDWR if _WINDOWS else os.O_RDONLY)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        os.fsync(fd)
        return PayloadFacts(True, True, info.st_size, f"{info.st_dev}:{info.st_ino}")
    except OSError:
        return None
    finally:
        os.close(fd)


def observe_material(target: str, member_paths=()) -> dict:
    """Read-only observation of one materialization target and the member
    paths already durably recorded beneath it. Never walks a directory: only
    the target and the named members are observed, each by ``observe_path``."""
    members = []
    for value in member_paths:
        relative = _relative(value)
        if relative is None:
            members.append({"relative_path": value, "exists": None, "type": "unavailable",
                            "error": "invalid_relative_path"})
            continue
        members.append({"relative_path": relative.as_posix(),
                        **observe_path(str(Path(target).joinpath(*relative.parts)))})
    return {"target": observe_path(target), "members": members}


def _collection_census(base: Path, footprint: ExecutionFootprint):
    """Every final file actually present beneath a dedicated collection root,
    as relative paths, excluding only declared transient files and trees.
    ``None`` when the tree holds anything that is not a plain directory or
    regular file (a symlink, device, fifo...) outside declared transients."""
    transient = {os.path.normpath(str(item)) for item in footprint.transient_paths}
    trees = tuple(os.path.normpath(str(item)) for item in footprint.transient_trees)

    def excluded(path: str) -> bool:
        path = os.path.normpath(path)
        return path in transient or any(path == tree or path.startswith(tree + os.sep) for tree in trees)

    found = set()
    for current, dirs, files in os.walk(base, followlinks=False):
        kept = []
        for name in dirs:
            path = os.path.join(current, name)
            if excluded(path):
                continue
            if stat.S_ISLNK(os.lstat(path).st_mode):
                return None
            kept.append(name)
        dirs[:] = kept
        for name in files:
            path = os.path.join(current, name)
            if excluded(path):
                continue
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return None
            found.add(PurePosixPath(Path(path).relative_to(base).as_posix()))
    return found


def _collection_snapshot(root: str, plan: MaterializationPlan, result: MaterializationResult,
                         footprint: ExecutionFootprint):
    """The verified, complete state of a collection: every reported entry is a
    unique, non-symlinked regular file beneath the root, never transient, and
    matches any reported size -- AND the report accounts for exactly the final
    files actually present (an unreported produced file is a failure, not
    silently omitted from the durable record)."""
    base = Path(plan.root)
    try:
        validate_target(root, plan.root)
        info = os.lstat(base)
    except (TransferError, OSError):
        return None
    if not stat.S_ISDIR(info.st_mode) or result.kind != MaterializationKind.COLLECTION or not result.entries:
        return None
    transient = {os.path.normpath(str(item)) for item in footprint.transient_paths}
    trees = tuple(os.path.normpath(str(item)) for item in footprint.transient_trees)
    seen, snapshot = set(), []
    for entry in result.entries:
        if not isinstance(entry, MaterializedEntry):
            return None
        relative = _relative(entry.relative_path)
        if relative is None or relative in seen:
            return None
        seen.add(relative)
        path = os.path.normpath(str(base / relative))
        if path in transient or any(path == tree or path.startswith(tree + os.sep) for tree in trees):
            return None
        stat_info = _regular_beneath(base, relative)
        if stat_info is None:
            return None
        if entry.bytes is not None and (not isinstance(entry.bytes, int) or entry.bytes != stat_info.st_size):
            return None
        snapshot.append((relative.as_posix(), path, stat_info.st_size, stat_info.st_mtime_ns, stat_info.st_ino))
    try:
        census = _collection_census(base, footprint)
    except OSError:
        return None
    if census is None or census != seen:
        return None
    return tuple(sorted(snapshot))


async def verify_materialization(
    root: str, plan: MaterializationPlan, result: MaterializationResult | None, footprint: ExecutionFootprint, *,
    reported_bytes: int = 0, observed_total: int = 0, recorded_bytes: int = 0, integrity=(), delay=3.25,
) -> VerifiedMaterialization | None:
    """THE verification of what a succeeded execution claims it produced.

    The executor's report is a fact to verify, never to trust: FILE must name
    exactly the plan's target and passes the hardened stable-file verification
    (``stable_material_size``: size reconciliation, O_NOFOLLOW, regular file,
    integrity, stability delay, transient-path exclusion, explicit known-zero
    semantics); COLLECTION entries must each be a regular, non-symlinked file
    beneath the dedicated root, unique, never a declared transient path, match
    any reported size, and hold still across the stability delay."""
    if not isinstance(result, MaterializationResult) or result.kind != plan.kind:
        return None
    try:
        transient = validate_plan(root, plan, footprint)
    except TransferError:
        return None
    if plan.kind == MaterializationKind.FILE:
        if len(result.entries) != 1 or not isinstance(result.entries[0], MaterializedEntry):
            return None
        entry = result.entries[0]
        relative = _relative(entry.relative_path)
        # The same file by the platform's own rule for paths: on Windows names
        # compare without case (an executor reports what the disk says, and a
        # folder that already exists keeps its own case); elsewhere exactly.
        # The payload checked below is the plan's own target (1.0.8, WS-A10).
        if relative is None or (os.path.normcase(os.path.normpath(str(Path(plan.root) / relative)))
                                != os.path.normcase(os.path.normpath(plan.target))):
            return None
        size = await stable_material_size(
            plan.target, reported_bytes, observed_total, recorded_bytes=recorded_bytes, sidecars=transient,
            integrity=integrity, delay=delay,
        )
        if size is None or (entry.bytes is not None and entry.bytes not in (0, size)):
            return None
        knowledge = SizeKnowledge.KNOWN_POSITIVE if size > 0 else SizeKnowledge.KNOWN_ZERO
        return VerifiedMaterialization(
            MaterializationResult(MaterializationKind.FILE, (MaterializedEntry(relative.as_posix(), size),)),
            (plan.target,), size, knowledge,
        )
    first = await asyncio.to_thread(_collection_snapshot, root, plan, result, footprint)
    if first is None:
        return None
    await asyncio.sleep(delay)
    if await asyncio.to_thread(_collection_snapshot, root, plan, result, footprint) != first:
        return None
    total = sum(item[2] for item in first)
    if total <= 0:
        return None
    return VerifiedMaterialization(
        MaterializationResult(MaterializationKind.COLLECTION, tuple(
            MaterializedEntry(item[0], item[2]) for item in first)),
        tuple(item[1] for item in first), total, SizeKnowledge.KNOWN_POSITIVE,
    )


def verified_material_paths(root: str, plan: MaterializationPlan, result: MaterializationResult | None,
                            footprint: ExecutionFootprint, *, expected_bytes: int, allow_empty=False,
                            integrity=()) -> tuple[str, ...] | None:
    """Delivery-time re-verification of already verified material, without a
    stability delay. FILE re-checks the exact payload; COLLECTION re-checks
    every durably recorded entry. ``None`` means the material is gone/changed."""
    if plan.kind == MaterializationKind.FILE:
        if payload_matches(plan.target, expected_bytes, (*footprint.transient_paths, *footprint.transient_trees),
                           integrity, allow_empty=allow_empty):
            return (plan.target,)
        return None
    if result is None:
        return None
    snapshot = _collection_snapshot(root, plan, result, footprint)
    return tuple(item[1] for item in snapshot) if snapshot is not None else None


def _remove_tree(path: str) -> None:
    """Remove a directory tree without following any symlink; a non-directory
    at a tree position is a policy violation, never silently unlinked."""
    if not os.path.lexists(path):
        return
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        raise _policy_violation(Stage.CLEANUP)
    shutil.rmtree(path)


def _prune_empty_parents(base: Path, target: Path) -> None:
    """Reclaim the empty directory scaffolding a retired FILE target leaves.

    ``rmdir`` semantics only, never recursive: the first directory that still
    holds anything at all -- a sibling artifact, another transfer's work,
    operator material -- ends the walk and is left exactly as it was. The
    configured download root is a boundary and is never removed.

    The ancestor chain is established LEXICALLY, before anything is removed,
    and a symlinked component ends it. Resolving first would defeat exactly
    that check: resolution has already traversed the link, so what is then
    inspected is the real directory the link points at, never the link -- and
    pruning that directory would delete material outside this plan's own path
    and strand the link. A chain that does not lexically reach the download
    root prunes nothing.
    """
    ancestors = []
    current = target.parent
    while current != base:
        if not current.is_relative_to(base) or current == current.parent or is_link(current):
            return
        ancestors.append(current)
        current = current.parent
    for directory in ancestors:
        try:
            directory.rmdir()
        except OSError:
            return


def retire_native_state(root: str, plan: MaterializationPlan, footprint: ExecutionFootprint) -> None:
    """Discard an execution's private native transient state (a resume/control
    file or partial tree) while leaving its materialization boundary -- the
    payload DownloadPulse material truth describes -- untouched. The caller has
    already proven the execution owns it. Never follows a symlink."""
    base = Path(root).resolve()
    transient = tuple(str(item) for item in footprint.transient_paths)
    trees = tuple(str(item) for item in footprint.transient_trees)
    for item in (*transient, *trees):
        path = Path(item)
        if is_link(path) or not path.resolve().is_relative_to(base) or path.resolve() == base:
            raise _policy_violation(Stage.CLEANUP)
    try:
        for item in transient:
            Path(item).unlink(missing_ok=True)
        for item in trees:
            _remove_tree(item)
    except OSError as exc:
        raise TransferError(NormalizedError(Domain.LOCAL_RESOURCE, Category.LOCAL_CLEANUP_FAILED, Stage.CLEANUP,
                                            retryability=Retryability.AFTER_RESOURCE_CHANGE)) from exc


def retire_materialization(root: str, plan: MaterializationPlan, footprint: ExecutionFootprint, *,
                           owned: bool, prune_empty_parents: bool = False) -> None:
    """Retire an execution's invalid or superseded material inside download
    storage -- ONLY under positive durable ownership (``owned``: the
    execution's material authority, established at admission). Without it
    nothing is deleted: not the FILE target, not a COLLECTION root, not any
    declared transient file or tree. With it: the FILE target or the dedicated
    COLLECTION root (recursively), plus every declared transient file and
    tree. Removal never follows a symlink.

    ``prune_empty_parents`` additionally reclaims the empty path scaffolding a
    removed FILE target leaves behind (see ``_prune_empty_parents``). A
    COLLECTION plan already owns its dedicated root, which this function
    removes whole, so it is unaffected."""
    if not owned:
        return
    base = Path(root).resolve()
    transient = tuple(str(item) for item in footprint.transient_paths)
    trees = tuple(str(item) for item in footprint.transient_trees)
    boundary = _boundary(plan)
    for item in (boundary, *transient, *trees):
        path = Path(item)
        if is_link(path) or not path.resolve().is_relative_to(base) or path.resolve() == base:
            raise _policy_violation(Stage.CLEANUP)
    try:
        for item in transient:
            Path(item).unlink(missing_ok=True)
        for item in trees:
            _remove_tree(item)
        if plan.kind == MaterializationKind.FILE:
            Path(boundary).unlink(missing_ok=True)
            if prune_empty_parents:
                _prune_empty_parents(base, Path(boundary))
        else:
            _remove_tree(boundary)
    except OSError as exc:
        raise TransferError(NormalizedError(Domain.LOCAL_RESOURCE, Category.LOCAL_CLEANUP_FAILED, Stage.CLEANUP,
                                            retryability=Retryability.AFTER_RESOURCE_CHANGE)) from exc


# Outcomes of ``remove_empty_directory``.
DIRECTORY_REMOVED = "removed"
DIRECTORY_ABSENT = "absent"
DIRECTORY_NOT_EMPTY = "not_empty"
DIRECTORY_REFUSED = "refused"


def _parts_beneath(root: str, target: str) -> tuple[str, list[str]] | None:
    """The normal root and the path components of ``target`` below it, or
    ``None`` for anything but an exact, already-normal path strictly beneath
    the root: ".." or "." is never resolved lexically (a lexical ".." after a
    symlinked component means elsewhere)."""
    base, path = os.path.normpath(str(root)), str(target)
    if _WINDOWS:
        # ``native_absolute`` also refuses streams, devices and names Windows
        # would rewrite; the case-insensitive containment is Windows'.
        if (not native_absolute(base) or not native_absolute(path) or not path_within(base, path)
                or path_within(path, base)):
            return None
    elif (os.path.normpath(path) != path or not os.path.isabs(base) or not os.path.isabs(path) or path == base
          or not path.startswith(base.rstrip("/") + "/")):
        return None
    parts = path[len(base.rstrip(os.sep)) + 1:].split(os.sep)
    return None if any(part in {"", ".", ".."} for part in parts) else (base, parts)


def _open_parent(base: str, parts: list[str]) -> int:
    """POSIX: a descriptor of the directory holding the last of ``parts``,
    every component opened relative to its parent's, no symlink followed.
    ``OSError`` names what stopped the walk; the caller closes the result."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    parent = os.open(base, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
    except OSError:
        os.close(parent)
        raise
    return parent


# Outcomes for one recorded file (``take_recorded_file``, ``PayloadDeletion``).
FILE_REMOVED = "removed"
FILE_ABSENT = "absent"
FILE_CHANGED = "changed"
FILE_REFUSED = "refused"
FILE_RECORDED = "recorded"
FILE_HELD = "held"
WRITER_ACTIVE = "writer_active"
FILE_FAILED = "failed"


# renameat2(RENAME_NOREPLACE) on Linux, renameatx_np(RENAME_EXCL) on macOS.
_NO_REPLACE = {"linux": ("renameat2", 1), "darwin": ("renameatx_np", 4)}.get(sys.platform)


def _rename_no_replace(source: str, source_fd: int, target: str, target_fd: int) -> None:
    """Move one directory entry in ONE step that fails (``EEXIST``) rather
    than replace anything. ``OSError`` ``ENOSYS`` where the platform cannot."""
    call = getattr(ctypes.CDLL(None, use_errno=True), _NO_REPLACE[0], None) if _NO_REPLACE else None
    if call is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    call.restype = ctypes.c_int
    if call(source_fd, os.fsencode(source), target_fd, os.fsencode(target), _NO_REPLACE[1]):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _recorded_parent(root: str, target: str, identity: str) -> tuple[int, str] | str:
    """POSIX: a descriptor of the directory holding ``target``, reached without
    following a link, and the last name; or the outcome that stopped it."""
    beneath = _parts_beneath(root, target)
    if (beneath is None or not re.fullmatch(r"[0-9]+:[0-9]+", str(identity or ""))
            or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or not {os.open, os.stat, os.mkdir, os.rename, os.unlink, os.rmdir} <= os.supports_dir_fd):
        return FILE_REFUSED
    base, parts = beneath
    if not os.path.isdir(base):
        return FILE_FAILED                                # the storage itself is not there: nothing is known
    try:
        return _open_parent(base, parts), parts[-1]
    except FileNotFoundError:
        return FILE_ABSENT
    except OSError as exc:
        return FILE_REFUSED if exc.errno in {errno.ELOOP, errno.ENOTDIR} else FILE_FAILED


def _entry_identity(name: str, parent: int) -> tuple[str, os.stat_result] | None:
    try:
        facts = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return f"{facts.st_dev}:{facts.st_ino}", facts


def _recorded_entry(name: str, parent: int, size: int, identity: str) -> bool | None:
    """Whether the entry ``name`` is the recorded regular file; ``None``: no entry."""
    found = _entry_identity(name, parent)
    return None if found is None else (
        stat.S_ISREG(found[1].st_mode) and (found[0], found[1].st_size) == (identity, int(size)))


def take_recorded_file(root: str, target: str, *, size: int, identity: str) -> str:
    """Whether the one regular file at ``target`` beneath ``root`` is still the
    file DownloadPulse recorded there: the whole recorded ``identity``
    (``PayloadFacts.identity``, filesystem and file) and ``size``. Every
    component is opened relative to its parent without following a link.

    On Windows such a file is deleted here, checked and removed through one
    handle of the file itself: ``"removed"``. POSIX can unlink only a name,
    under which another process may put another file at any instant, so there
    nothing is touched and ``"recorded"`` says the file may be held
    (``PayloadDeletion``).

    Otherwise ``"absent"`` (nothing there), ``"changed"`` (another file, or
    another size), ``"refused"`` (outside ``root``, a link or non-directory on
    the way, no recorded identity) or ``"failed"`` (the storage could not
    answer: worth another try). Never raises for these.
    """
    if _WINDOWS:
        beneath = _parts_beneath(root, target)
        if beneath is None or not re.fullmatch(r"[0-9]+:[0-9]+", str(identity or "")):
            return FILE_REFUSED
        return _remove_recorded_file_windows(*beneath, size=int(size), identity=identity)
    opened = _recorded_parent(root, target, identity)
    if isinstance(opened, str):
        return opened
    parent, name = opened
    try:
        return {None: FILE_ABSENT, True: FILE_RECORDED, False: FILE_CHANGED}[_recorded_entry(name, parent, size, identity)]
    except OSError:
        return FILE_FAILED
    finally:
        os.close(parent)


_QUARANTINE = ".downloadpulse-delete-"
_DIRECTORY_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0))


def _private(facts: os.stat_result) -> bool:
    return stat.S_ISDIR(facts.st_mode) and facts.st_uid == os.geteuid() and not facts.st_mode & 0o022


def _create_quarantine(root: str, place: str) -> tuple[str, str] | str:
    """A NEW empty directory in ``place`` that only this process's user can
    change: ``(name, identity)``, or the outcome that prevented it. Its name is
    random and an existing one is never used. POSIX cannot create a directory
    and identify it in one step: between the two another process could put
    another directory under this random name, and only an empty one of the same
    user, not writable by others, would be taken for it. A storage that ignores
    owners and modes cannot give one, and is refused."""
    name = _QUARANTINE + secrets.token_hex(16)
    opened = _recorded_parent(root, os.path.join(place, name), "0:0")
    if isinstance(opened, str):
        return opened
    parent, _name = opened
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
        held = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
        try:
            facts, empty = os.fstat(held), not os.listdir(held)
        finally:
            os.close(held)
        identity = f"{facts.st_dev}:{facts.st_ino}"
        if _private(facts) and empty:
            return name, identity
        if empty and facts.st_uid == os.geteuid():
            _remove_quarantine_entry(parent, name, identity)
        return FILE_REFUSED
    except OSError:
        return FILE_FAILED
    finally:
        os.close(parent)


def _open_quarantine(root: str, place: str, name: str, identity: str) -> tuple[int, int] | None:
    """``(parent, directory)`` descriptors of the directory ``_create_quarantine``
    made, or ``None`` when the name holds nothing or anything else, which is
    left alone. ``OSError``: the storage could not answer."""
    opened = _recorded_parent(root, os.path.join(place, name), identity)
    if isinstance(opened, str):
        if opened == FILE_FAILED:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return None
    parent, held = opened[0], None
    try:
        held = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
        facts = os.fstat(held)
        if _private(facts) and f"{facts.st_dev}:{facts.st_ino}" == identity:
            result, parent, held = (parent, held), None, None
            return result
        return None
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP, errno.ENOTDIR}:
            return None
        raise
    finally:
        for descriptor in (held, parent):
            if descriptor is not None:
                os.close(descriptor)


def _remove_quarantine_entry(parent: int, name: str, identity: str) -> bool:
    """Remove the directory made as ``name`` while the name still is that
    directory; the kernel refuses one that is not empty. POSIX has no removal
    conditional on identity: between the two calls another process could put
    another EMPTY directory under this random name, and that one would go."""
    try:
        found = _entry_identity(name, parent)
        if found is None or found[0] != identity:
            return False
        os.rmdir(name, dir_fd=parent)                     # refused by the kernel unless it is empty
        return True
    except OSError:
        return False


def _hold(held: int, entry: str, root: str, target: str, size: int, identity: str) -> str:
    """Move the recorded file at ``target`` into the quarantine as ``entry``
    and identify it THERE: ``"held"``. What another process put under the name
    meanwhile is moved too, recognized, and put back: ``"changed"``. An entry
    an interrupted call already moved is decided the same way, and is looked
    for FIRST: its folder may be gone since, while the file is here."""
    try:
        found = _recorded_entry(entry, held, size, identity)
    except OSError:
        return FILE_FAILED
    opened = _recorded_parent(root, target, identity)
    if isinstance(opened, str):
        if found is None or opened == FILE_FAILED:
            return opened
        return FILE_HELD if found else FILE_CHANGED       # nowhere to put another file back: it stays here, whole
    parent, name = opened
    try:
        if found and _recorded_entry(name, parent, size, identity):
            os.unlink(entry, dir_fd=held)                 # put back by a hard link, then interrupted: it has its name
            found = None
        if found is None:
            there = _recorded_entry(name, parent, size, identity)
            if not there:
                return FILE_ABSENT if there is None else FILE_CHANGED       # nothing is moved
            try:
                os.rename(name, entry, src_dir_fd=parent, dst_dir_fd=held)  # absent in a private place: replaces nothing
            except FileNotFoundError:
                return FILE_ABSENT
            except OSError as exc:
                return FILE_REFUSED if exc.errno == errno.EXDEV else FILE_FAILED
            found = _recorded_entry(entry, held, size, identity)
        if found:
            return FILE_HELD
        _put_back(held, entry, parent, name)
        return FILE_CHANGED
    except OSError:
        return FILE_FAILED
    finally:
        os.close(parent)


def _move_no_replace(source: str, source_fd: int, target: str, target_fd: int) -> None:
    """``_rename_no_replace``, or a hard link where the storage has no such
    move (FUSE and network mounts): neither ever replaces an entry."""
    try:
        return _rename_no_replace(source, source_fd, target, target_fd)
    except FileExistsError:
        raise
    except OSError:
        os.link(source, target, src_dir_fd=source_fd, dst_dir_fd=target_fd, follow_symlinks=False)
        os.unlink(source, dir_fd=source_fd)


def _put_back(held: int, entry: str, parent: int, name: str) -> None:
    """Return a held entry to its name, never over another: beside it, under a
    new name, when another entry has it by now. An entry the storage cannot
    move back this way stays in the quarantine, whole."""
    stem, suffix = os.path.splitext(name)
    for target in (name, f"{stem[:40]}.kept-{secrets.token_hex(8)}{suffix[:16]}"):
        try:
            return _move_no_replace(entry, held, target, parent)
        except FileExistsError:
            continue
        except (OSError, NotImplementedError):
            return


@dataclass
class PayloadDeletion:
    """The deletion of ONE execution attempt's recorded files, in stages the
    caller commits one by one (``TransferRepository.discharge_payload_deletion``).

    ``letters`` is the durable outcome of EACH file, in the order the completion
    recorded them: ``p`` pending, ``h`` held (identified inside the quarantine;
    only its deletion comes next), ``d`` deleted, ``m`` missing, ``k`` kept,
    ``f`` failed. A decided file is never looked at again, whatever its path
    holds later. ``quarantine`` is the ``(name, identity)`` of the directory
    this deletion created in ``place``: recorded before anything is moved into
    it, so after an interruption that very directory is recognized and any
    other -- by the same name, or the same kind of name -- is left alone.

    What an interruption leaves is always decidable: a ``p`` file is at its
    path or in the quarantine, and an ``h`` file that is in neither place was
    deleted here, since nothing puts an ``h`` file back.
    """
    root: str
    place: str
    files: tuple[tuple[str, int, str], ...]
    letters: list[str]
    quarantine: tuple[str, str] | None = None
    authority: str = ""                                   # why nothing may be deleted now; "" when it may
    claimed: Callable[[str], bool] = lambda _path: False  # another transfer's path
    reason: str = ""

    def _decide(self, index: int, outcome: str) -> None:
        self.letters[index] = {FILE_REMOVED: "d", FILE_ABSENT: "m", FILE_CHANGED: "k", FILE_REFUSED: "k",
                               FILE_HELD: "h"}.get(outcome, "p")
        if outcome in (FILE_FAILED, FILE_CHANGED, FILE_REFUSED) and self.reason != FILE_FAILED:
            self.reason = outcome if outcome != FILE_REFUSED else self.reason or outcome

    def _open(self) -> tuple[int, int] | None:
        if self.quarantine is None:
            return None
        try:
            opened = _open_quarantine(self.root, self.place, *self.quarantine)
        except OSError:
            self.reason = FILE_FAILED
            return None
        if opened is None:                                # not there, or not ours: what it holds is unknown
            self.quarantine = None
            for index, letter in enumerate(self.letters):
                path, size, identity = self.files[index]
                if letter == "h" or (letter == "p" and take_recorded_file(
                        self.root, path, size=size, identity=identity) == FILE_ABSENT):
                    self._decide(index, FILE_CHANGED)     # it may be in there: never "missing"
        return opened

    def _pending(self, letter: str = "p") -> list[int]:
        return [index for index, item in enumerate(self.letters) if item == letter]

    def take(self) -> None:
        """Decide what is plain already, and create the quarantine for the rest."""
        if self.authority:
            return
        for descriptor in self._open() or ():
            os.close(descriptor)
        if self.quarantine is not None:
            return                                        # interrupted: ``hold`` goes on with it
        recorded = []
        for index in self._pending():
            path, size, identity = self.files[index]
            outcome = FILE_REFUSED if self.claimed(path) else take_recorded_file(
                self.root, path, size=size, identity=identity)
            self._decide(index, outcome)
            if outcome == FILE_RECORDED:
                recorded.append(index)
        if recorded:
            made = _create_quarantine(self.root, self.place)
            if isinstance(made, str):
                for index in recorded:
                    self._decide(index, FILE_FAILED if made == FILE_ABSENT else made)
            else:
                self.quarantine = made

    def hold(self) -> None:
        """Move the recorded files into the quarantine and identify them there."""
        opened = None if self.authority else self._open()
        if opened is None:
            return
        try:
            for index in self._pending():
                if not self.claimed(self.files[index][0]):
                    path, size, identity = self.files[index]
                    self._decide(index, _hold(opened[1], str(index), self.root, path, size, identity))
        finally:
            for descriptor in opened:
                os.close(descriptor)

    def delete(self) -> None:
        """Delete the held files. One that may not be deleted now, or could not
        be, is pending again: recorded so before ``settle`` puts it back."""
        opened = self._open() if "h" in self.letters else None
        if opened is None:
            return
        try:
            for index in self._pending("h"):
                path, size, identity = self.files[index]
                try:
                    found = _recorded_entry(str(index), opened[1], size, identity)
                    if found and not self.authority and not self.claimed(path):
                        os.unlink(str(index), dir_fd=opened[1])
                        found = None
                    self._decide(index, FILE_REMOVED if found is None else FILE_RECORDED)
                except OSError:
                    self._decide(index, FILE_FAILED)
        finally:
            for descriptor in opened:
                os.close(descriptor)

    def settle(self) -> None:
        """Put back what is still in the quarantine and remove it, empty."""
        opened = self._open()
        if opened is not None:
            parent, held = opened
            try:
                for index, (path, _size, identity) in enumerate(self.files):
                    try:
                        if self.letters[index] in "dh" or _entry_identity(str(index), held) is None:
                            continue
                    except OSError:
                        continue
                    beside = _recorded_parent(self.root, path, identity)
                    if not isinstance(beside, str):
                        try:
                            _put_back(held, str(index), *beside)
                        finally:
                            os.close(beside[0])
                if _remove_quarantine_entry(parent, *self.quarantine):
                    self.quarantine = None
            finally:
                for descriptor in opened:
                    os.close(descriptor)
        for index in self._pending():
            if (self.authority and self.authority != WRITER_ACTIVE) or self.claimed(self.files[index][0]):
                self._decide(index, FILE_REFUSED)


def remove_empty_directory(root: str, target: str) -> str:
    """Remove ``target`` if, at that instant, it is an empty directory
    DownloadPulse owns beneath ``root`` -- never anything else.

    Every component below ``root`` is opened relative to its parent's open
    descriptor with ``O_DIRECTORY | O_NOFOLLOW``, so no symlink anywhere on
    the way is followed and no component can be swapped behind a path
    string. The final name is checked through that parent descriptor
    (``lstat``: a real directory, on the parent's device -- never a mount
    point -- owned by this process's user) and removed with
    ``rmdir(name, dir_fd=parent)``: the kernel refuses a non-empty directory
    (``ENOTEMPTY``) and never follows or removes a symlink as a directory
    (``ENOTDIR``). Nothing is ever recursed into, unlinked or emptied.

    Returns ``"removed"``, ``"absent"`` (nothing there, or a path component
    gone), ``"not_empty"``, or ``"refused"`` (outside ``root``, the root
    itself, a symlink or non-directory anywhere, another owner or device,
    a permission error, or a platform without descriptor-relative
    ``rmdir``/``O_NOFOLLOW``). Never raises for any of those.

    On Windows the same walk uses handles: the root and each component below
    it are opened as the entry itself, never following a reparse point (a
    root that is one is refused), each component relative to its parent's
    open handle (``NtCreateFile`` with a root directory); the final directory
    must be a real directory on the root's volume owned by this process's
    user, and is deleted through that very handle, which Windows refuses for
    a non-empty directory.
    """
    beneath = _parts_beneath(root, target)
    if beneath is None:
        return DIRECTORY_REFUSED
    base, parts = beneath
    if _WINDOWS:
        # The root is opened as the entry itself too, so a root that is a
        # junction, directory symlink or other reparse point is refused by its
        # handle's own attributes, never followed to wherever it points.
        root_handle = _kernel32.CreateFileW(base, _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES,
                                            _SHARE_ALL, None, _OPEN_EXISTING,
                                            _FLAG_OPEN_REPARSE_POINT | _FLAG_BACKUP_SEMANTICS, None)
        if root_handle is None or root_handle == _INVALID_HANDLE:
            return DIRECTORY_REFUSED
        handles = [root_handle]
        try:
            facts = _handle_facts(root_handle)
            if facts is None or facts[0] & _ATTRIBUTE_REPARSE_POINT or not facts[0] & _ATTRIBUTE_DIRECTORY:
                return DIRECTORY_REFUSED
            volume, current = facts[1], root_handle
            for index, part in enumerate(parts):
                final = index == len(parts) - 1
                access = _FILE_READ_ATTRIBUTES | (
                    _DELETE | _READ_CONTROL if final else _FILE_LIST_DIRECTORY | _FILE_TRAVERSE)
                child, status = _open_relative(current, part, access)
                if child is None:
                    return DIRECTORY_ABSENT if status in _STATUS_MISSING else DIRECTORY_REFUSED
                handles.append(child)
                facts = _handle_facts(child)
                # A reparse point (symlink, junction, mount point), a
                # non-directory or another volume: never traversed or removed.
                if (facts is None or facts[0] & _ATTRIBUTE_REPARSE_POINT
                        or not facts[0] & _ATTRIBUTE_DIRECTORY or facts[1] != volume):
                    return DIRECTORY_REFUSED
                current = child
            if not _owned_by_this_user(current):
                return DIRECTORY_REFUSED
            delete = ctypes.c_ubyte(1)                    # FILE_DISPOSITION_INFO.DeleteFile
            if _kernel32.SetFileInformationByHandle(current, _FILE_DISPOSITION_INFO, ctypes.byref(delete), 1):
                return DIRECTORY_REMOVED                  # removed as this handle closes
            code = ctypes.get_last_error()
            if code == _ERROR_DIR_NOT_EMPTY:
                return DIRECTORY_NOT_EMPTY
            return DIRECTORY_ABSENT if code in {_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND} else DIRECTORY_REFUSED
        finally:
            for handle in reversed(handles):
                _kernel32.CloseHandle(handle)
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.rmdir not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.open not in os.supports_dir_fd):
        return DIRECTORY_REFUSED
    if not os.path.isdir(base):
        return DIRECTORY_REFUSED
    try:
        parent = _open_parent(base, parts)
    except FileNotFoundError:
        return DIRECTORY_ABSENT
    except OSError:
        return DIRECTORY_REFUSED                  # a symlink (ELOOP), a non-directory, no access
    try:
        name = parts[-1]
        try:
            facts = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return DIRECTORY_ABSENT
        except OSError:
            return DIRECTORY_REFUSED
        if (not stat.S_ISDIR(facts.st_mode) or facts.st_dev != os.fstat(parent).st_dev
                or facts.st_uid != os.geteuid()):
            return DIRECTORY_REFUSED
        try:
            os.rmdir(name, dir_fd=parent)
        except FileNotFoundError:
            return DIRECTORY_ABSENT
        except OSError as exc:
            return DIRECTORY_NOT_EMPTY if exc.errno in {errno.ENOTEMPTY, errno.EEXIST} else DIRECTORY_REFUSED
        return DIRECTORY_REMOVED
    finally:
        os.close(parent)


# ── Windows primitives: the documented kernel32/ntdll/advapi32 calls the
# Windows branches of ``open_no_follow`` and ``remove_empty_directory`` use ──

if _WINDOWS:
    _GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
    _DELETE, _READ_CONTROL, _SYNCHRONIZE = 0x00010000, 0x00020000, 0x00100000
    _FILE_LIST_DIRECTORY, _FILE_TRAVERSE, _FILE_READ_ATTRIBUTES = 0x0001, 0x0020, 0x0080
    _SHARE_ALL = 0x7                                      # read | write | delete
    _CREATE_NEW, _OPEN_EXISTING, _OPEN_ALWAYS = 1, 3, 4
    _FLAG_OPEN_REPARSE_POINT, _FLAG_BACKUP_SEMANTICS = 0x00200000, 0x02000000
    _ATTRIBUTE_DIRECTORY, _ATTRIBUTE_REPARSE_POINT = 0x10, 0x400
    # NtCreateFile: open (never create) a directory, as the entry itself.
    _NT_FILE_OPEN, _NT_DIRECTORY_FILE, _NT_SYNCHRONOUS_IO_NONALERT, _NT_OPEN_REPARSE_POINT = 1, 0x1, 0x20, 0x00200000
    _NT_NON_DIRECTORY_FILE = 0x40
    _OBJ_CASE_INSENSITIVE = 0x40
    _STATUS_MISSING = {0xC0000034, 0xC000003A}            # object name / path not found
    _STATUS_IS_A_DIRECTORY, _STATUS_NOT_A_DIRECTORY = 0xC00000BA, 0xC0000103
    _FILE_DISPOSITION_INFO = 4
    _ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND, _ERROR_DIR_NOT_EMPTY = 2, 3, 145
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _UnicodeString(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", wintypes.LPWSTR)]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                    ("ObjectName", ctypes.POINTER(_UnicodeString)), ("Attributes", wintypes.ULONG),
                    ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p)]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]

    class _FileInformation(ctypes.Structure):             # BY_HANDLE_FILE_INFORMATION
        _fields_ = [("dwFileAttributes", wintypes.DWORD), ("ftCreationTime", wintypes.FILETIME),
                    ("ftLastAccessTime", wintypes.FILETIME), ("ftLastWriteTime", wintypes.FILETIME),
                    ("dwVolumeSerialNumber", wintypes.DWORD), ("nFileSizeHigh", wintypes.DWORD),
                    ("nFileSizeLow", wintypes.DWORD), ("nNumberOfLinks", wintypes.DWORD),
                    ("nFileIndexHigh", wintypes.DWORD), ("nFileIndexLow", wintypes.DWORD)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    for _library, _name, _restype, _argtypes in (
            (_kernel32, "CreateFileW", wintypes.HANDLE, [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                         wintypes.HANDLE]),
            (_kernel32, "CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
            (_kernel32, "GetFileInformationByHandle", wintypes.BOOL, [wintypes.HANDLE,
                                                                      ctypes.POINTER(_FileInformation)]),
            (_kernel32, "SetFileInformationByHandle", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                                      wintypes.DWORD]),
            (_kernel32, "LocalFree", ctypes.c_void_p, [ctypes.c_void_p]),
            (_kernel32, "GetCurrentProcess", wintypes.HANDLE, []),
            (_ntdll, "NtCreateFile", ctypes.c_long, [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
                                                     ctypes.POINTER(_ObjectAttributes), ctypes.POINTER(_IoStatusBlock),
                                                     ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                                                     wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]),
            (_advapi32, "GetSecurityInfo", wintypes.DWORD, [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                                            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                                            ctypes.c_void_p, ctypes.c_void_p,
                                                            ctypes.POINTER(ctypes.c_void_p)]),
            (_advapi32, "EqualSid", wintypes.BOOL, [ctypes.c_void_p, ctypes.c_void_p]),
            (_advapi32, "OpenProcessToken", wintypes.BOOL, [wintypes.HANDLE, wintypes.DWORD,
                                                            ctypes.POINTER(wintypes.HANDLE)]),
            (_advapi32, "GetTokenInformation", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)])):
        getattr(_library, _name).restype = _restype
        getattr(_library, _name).argtypes = _argtypes

    def _windows_error(code: int, path: str | None = None) -> OSError:
        return OSError(0, ctypes.FormatError(code).strip(), path, code)

    def _handle_facts(handle) -> tuple[int, int] | None:
        """``(attributes, volume serial)`` of an open handle."""
        information = _FileInformation()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(information)):
            return None
        return information.dwFileAttributes, information.dwVolumeSerialNumber

    def _open_relative(parent, name: str, access: int, *, kind: int = _NT_DIRECTORY_FILE):
        """``NtCreateFile`` of directory ``name`` (or of a file: ``kind``
        ``_NT_NON_DIRECTORY_FILE``) relative to the open ``parent`` handle, as
        the entry itself: ``(handle, NTSTATUS)``, the handle None on failure."""
        # Counted in bytes of UTF-16, as Windows stores names: a character
        # outside the Basic Multilingual Plane is two units, not one.
        size = len(name.encode("utf-16-le", "surrogatepass"))
        object_name = _UnicodeString(size, size, name)
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(object_name),
                                       _OBJ_CASE_INSENSITIVE, None, None)
        handle, status_block = wintypes.HANDLE(), _IoStatusBlock()
        status = _ntdll.NtCreateFile(ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attributes),
                                     ctypes.byref(status_block), None, 0, _SHARE_ALL, _NT_FILE_OPEN,
                                     kind | _NT_SYNCHRONOUS_IO_NONALERT | _NT_OPEN_REPARSE_POINT,
                                     None, 0)
        if status < 0:
            return None, status & 0xFFFFFFFF
        return handle.value, 0

    def _remove_recorded_file_windows(base: str, parts: list[str], *, size: int, identity: str) -> str:
        """``take_recorded_file`` by handles: the root and each component
        opened as the entry itself, then the file checked and deleted through
        the one handle it was opened with. Its identity is read as the record's
        was (``os.fstat``), so the two are the same form of the same fact."""
        root_handle = _kernel32.CreateFileW(base, _FILE_LIST_DIRECTORY | _FILE_TRAVERSE | _FILE_READ_ATTRIBUTES,
                                            _SHARE_ALL, None, _OPEN_EXISTING,
                                            _FLAG_OPEN_REPARSE_POINT | _FLAG_BACKUP_SEMANTICS, None)
        if root_handle is None or root_handle == _INVALID_HANDLE:
            return FILE_FAILED
        handles, descriptor = [root_handle], None
        try:
            facts = _handle_facts(root_handle)
            if facts is None or facts[0] & _ATTRIBUTE_REPARSE_POINT or not facts[0] & _ATTRIBUTE_DIRECTORY:
                return FILE_REFUSED
            volume, current = facts[1], root_handle
            for index, part in enumerate(parts):
                final = index == len(parts) - 1
                child, status = _open_relative(
                    current, part, _FILE_READ_ATTRIBUTES | (_DELETE if final else _FILE_LIST_DIRECTORY | _FILE_TRAVERSE),
                    kind=_NT_NON_DIRECTORY_FILE if final else _NT_DIRECTORY_FILE)
                if child is None:                         # a folder has the file's name, a file a folder's: for good
                    return (FILE_ABSENT if status in _STATUS_MISSING else FILE_CHANGED if status == _STATUS_IS_A_DIRECTORY
                            else FILE_REFUSED if status == _STATUS_NOT_A_DIRECTORY else FILE_FAILED)
                handles.append(child)
                current = child
                facts = _handle_facts(child)
                if facts is None:
                    return FILE_FAILED
                if facts[0] & _ATTRIBUTE_REPARSE_POINT or facts[1] != volume:
                    return FILE_REFUSED
            descriptor = msvcrt.open_osfhandle(current, os.O_RDONLY)        # it owns the handle from here
            handles.pop()
            found = os.fstat(descriptor)
            if not stat.S_ISREG(found.st_mode) or (f"{found.st_dev}:{found.st_ino}", found.st_size) != (identity, size):
                return FILE_CHANGED
            delete = ctypes.c_ubyte(1)                    # FILE_DISPOSITION_INFO.DeleteFile
            if _kernel32.SetFileInformationByHandle(current, _FILE_DISPOSITION_INFO, ctypes.byref(delete), 1):
                return FILE_REMOVED                       # removed as this handle closes
            return FILE_FAILED
        except OSError:
            return FILE_FAILED
        finally:
            if descriptor is not None:
                os.close(descriptor)
            for handle in reversed(handles):
                _kernel32.CloseHandle(handle)

    def _process_user():
        """This process's user SID (the token's ``TokenUser``) and the buffer
        that keeps it alive for ``EqualSid``."""
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            raise _windows_error(ctypes.get_last_error())
        try:
            needed = wintypes.DWORD()
            _advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))          # TokenUser
            buffer = ctypes.create_string_buffer(needed.value)
            if not _advapi32.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
                raise _windows_error(ctypes.get_last_error())
        finally:
            _kernel32.CloseHandle(token)
        return buffer, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]          # TOKEN_USER.User.Sid

    _PROCESS_USER_BUFFER, _PROCESS_USER = _process_user()

    def _owned_by_this_user(handle) -> bool:
        owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        if _advapi32.GetSecurityInfo(handle, 1, 0x1, ctypes.byref(owner), None, None, None,  # SE_FILE_OBJECT, OWNER
                                     ctypes.byref(descriptor)) != 0:
            return False
        try:
            return bool(_advapi32.EqualSid(owner, _PROCESS_USER))
        finally:
            _kernel32.LocalFree(descriptor)
