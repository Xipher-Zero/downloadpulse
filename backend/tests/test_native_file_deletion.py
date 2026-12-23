"""Deleting downloaded files on the running system's own filesystem.

Every case makes, deletes and reads real files through the production owner
(``transfers.filesystem.PayloadDeletion``) and asserts both what is left on the
disk and each file's own recorded outcome. Nothing is timed, raced or retried:
an interruption is a deletion simply not carried on, and a replacement is made
before the stage that must notice it. The installers' build runs this file on
macOS and Windows (``native_deletion``), the systems no other workflow has.
"""
from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path

import pytest

from transfers import filesystem

pytestmark = pytest.mark.native_deletion

WINDOWS = os.name == "nt"
STAGES = ("take", "hold", "delete", "settle")
posix_only = pytest.mark.only_on(not WINDOWS, reason="POSIX removes a name, through a quarantine")
windows_only = pytest.mark.only_on(WINDOWS, reason="Windows removes a file through its handle")


@pytest.fixture
def root(tmp_path):
    (tmp_path / "downloads" / "Show").mkdir(parents=True)
    return tmp_path / "downloads"


def write(path: Path, content: bytes = b"recorded") -> tuple[str, int, str]:
    """A file as the completion of a download records it: path, size, identity."""
    path.write_bytes(content)
    return str(path), len(content), filesystem.payload_facts(str(path)).identity


def deletion(root: Path, *files, letters=None, **facts) -> filesystem.PayloadDeletion:
    return filesystem.PayloadDeletion(root=str(root), place=os.path.dirname(files[0][0]), files=files,
                                      letters=list(letters or "p" * len(files)), **facts)


def carry_on(work: filesystem.PayloadDeletion, *stages) -> str:
    for stage in stages or STAGES:
        getattr(work, stage)()
    return "".join(work.letters)


def resumed(work: filesystem.PayloadDeletion, **facts) -> filesystem.PayloadDeletion:
    """Another process going on from what was recorded: nothing else survives."""
    return filesystem.PayloadDeletion(root=work.root, place=work.place, files=work.files,
                                      letters=list(work.letters), quarantine=work.quarantine, **facts)


def on_disk(folder: Path) -> dict[str, bytes]:
    return {item.relative_to(folder).as_posix(): item.read_bytes() for item in folder.rglob("*") if item.is_file()}


def test_each_file_has_its_own_outcome_and_only_the_recorded_ones_go(root):
    show = root / "Show"
    first, edited, gone, last = (write(show / name) for name in ("1.mkv", "2.mkv", "3.mkv", "4.mkv"))
    (show / "2.mkv").write_bytes(b"edited by the operator")
    (show / "3.mkv").unlink()
    (show / "subtitle.srt").write_bytes(b"theirs")
    work = deletion(root, first, edited, gone, last)
    assert carry_on(work) == "dkmd" and work.reason == filesystem.FILE_CHANGED
    assert on_disk(root) == {"Show/2.mkv": b"edited by the operator", "Show/subtitle.srt": b"theirs"}
    assert sorted(item.name for item in show.iterdir()) == ["2.mkv", "subtitle.srt"]      # and nothing of ours


# Windows counts a name in UTF-16 units: a character outside the Basic
# Multilingual Plane is one in Python and two there. Counted as one, the name
# loses its end, and the name that is left can be another file's.
@pytest.mark.parametrize("name, cut", [
    ("episode one.mkv", "episode one.mk"), ("映画.mkv", "映画.mk"), ("\N{CLAPPER BOARD}.mkv", "\N{CLAPPER BOARD}.mk"),
    ("\N{CLAPPER BOARD}" * 3 + " 映画.mkv", "\N{CLAPPER BOARD}" * 3 + " 映画"),
    ("\U00020BB7" * 60, "\U00020BB7" * 30)], ids=["ascii", "bmp", "astral", "mixed", "long"])
@pytest.mark.parametrize("place", ["Show", "Show \N{CLAPPER BOARD}"], ids=["plain-folder", "astral-folder"])
def test_the_whole_name_is_the_name(root, name, cut, place):
    folder = root / place
    folder.mkdir(exist_ok=True)
    recorded = write(folder / name)
    write(folder / cut, b"theirs")
    assert carry_on(deletion(root, recorded)) == "d"
    assert on_disk(folder) == {cut: b"theirs"}


@pytest.mark.parametrize("since", ["another_file", "folder", "resized", "file_for_its_folder"])
def test_what_took_a_recorded_files_name_is_kept_whole(root, since):
    path = root / "Show" / "episode.mkv"
    recorded = write(path)
    kept = {"Show/episode.mkv": b"theirs!!"}
    if since == "another_file":                                       # the same size: only the identity tells
        write(root / "incoming", b"theirs!!")
        os.replace(root / "incoming", path)
    elif since == "folder":
        path.unlink()
        path.mkdir()
        (path / "inside").write_bytes(b"theirs")
        kept = {"Show/episode.mkv/inside": b"theirs"}
    elif since == "file_for_its_folder":
        path.unlink()
        path.parent.rmdir()
        path.parent.write_bytes(b"theirs")
        kept = {"Show": b"theirs"}
    else:
        path.write_bytes(b"longer than it was")
        kept = {"Show/episode.mkv": b"longer than it was"}
    assert carry_on(deletion(root, recorded)) == "k"
    assert on_disk(root) == kept


def test_a_decided_file_is_never_looked_at_again(root):
    done, waiting = write(root / "Show" / "1.mkv"), write(root / "Show" / "2.mkv")
    # Interrupted once the first was recorded as deleted; its name is in use again since, by the very file.
    assert carry_on(deletion(root, done, waiting, letters="dp")) == "dd"
    assert on_disk(root) == {"Show/1.mkv": b"recorded"}


def test_nothing_is_reached_through_a_linked_folder(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    _path, size, identity = write(outside / "file.bin")
    link = root / "linked"
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))               # needs no privilege, unlike a symbolic link
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        work = deletion(root, (str(link / "file.bin"), size, identity))
        assert carry_on(work) == "k" and work.reason == filesystem.FILE_REFUSED
        assert on_disk(outside) == {"file.bin": b"recorded"}
    finally:
        os.rmdir(link) if WINDOWS else link.unlink()


def test_another_name_of_the_same_file_keeps_its_content(root):
    recorded = write(root / "Show" / "episode.mkv")
    os.link(recorded[0], root / "library.mkv")
    assert carry_on(deletion(root, recorded)) == "d"
    assert on_disk(root) == {"library.mkv": b"recorded"}


@windows_only
def test_a_file_windows_will_not_give_up_is_pending_never_deleted(root):
    """In use by a program that does not share deletion, or read-only: a
    failure to try again, and the file is whole. Free again, it goes."""
    used, protected = write(root / "Show" / "used.mkv"), write(root / "Show" / "protected.mkv")
    os.chmod(protected[0], stat.S_IREAD)
    work = deletion(root, used, protected)
    with open(used[0], "rb") as held:                                 # shares reading and writing only
        assert carry_on(work) == "pp" and work.reason == filesystem.FILE_FAILED
        assert held.read() == b"recorded"
    assert on_disk(root) == {"Show/protected.mkv": b"recorded", "Show/used.mkv": b"recorded"}
    os.chmod(protected[0], stat.S_IREAD | stat.S_IWRITE)
    assert carry_on(resumed(work)) == "dd" and on_disk(root) == {}


@windows_only
def test_interrupted_on_windows_a_deleted_file_is_not_there_and_the_rest_go(root):
    """There is no quarantine: a file deleted but not yet recorded so is found gone."""
    first, second = write(root / "Show" / "1.mkv"), write(root / "Show" / "2.mkv")
    assert carry_on(deletion(root, first), "take") == "d"             # ... and the process ended before recording it
    work = deletion(root, first, second)
    assert carry_on(work) == "md" and work.quarantine is None
    assert on_disk(root) == {} and list((root / "Show").iterdir()) == []


@posix_only
@pytest.mark.parametrize("stopped_after", STAGES[:3])
def test_a_deletion_stopped_between_stages_is_finished_by_the_next_process(root, stopped_after):
    first, edited, last = (write(root / "Show" / name) for name in ("1.mkv", "2.mkv", "3.mkv"))
    (root / "Show" / "2.mkv").write_bytes(b"edited by the operator")
    work = deletion(root, first, edited, last)
    letters = carry_on(work, *STAGES[:STAGES.index(stopped_after) + 1])
    assert letters == {"take": "pkp", "hold": "hkh", "delete": "dkd"}[stopped_after]
    assert sorted(on_disk(root).values()) == sorted(
        [b"edited by the operator"] + ([] if stopped_after == "delete" else [b"recorded"] * 2))
    after = resumed(work)
    assert carry_on(after) == "dkd" and after.quarantine is None
    assert [item.name for item in (root / "Show").iterdir()] == ["2.mkv"]


@posix_only
@pytest.mark.parametrize("name_taken", [False, True], ids=["name-free", "name-taken"])
def test_held_files_no_longer_authorized_go_back_and_replace_nothing(root, name_taken):
    recorded = write(root / "Show" / "episode.mkv")
    work = deletion(root, recorded)
    assert carry_on(work, "take", "hold") == "h" and not Path(recorded[0]).exists()
    if name_taken:
        write(root / "Show" / "episode.mkv", b"theirs")
    after = resumed(work, authority="shared")
    assert carry_on(after) == "k" and after.quarantine is None
    found = on_disk(root / "Show")
    assert found.pop("episode.mkv") == (b"theirs" if name_taken else b"recorded")
    assert list(found.values()) == ([b"recorded"] if name_taken else [])          # beside it, under a name of its own
    assert all(".kept-" in name for name in found)
    assert not [item for item in (root / "Show").iterdir() if item.is_dir()]


@posix_only
def test_a_quarantine_replaced_while_stopped_is_left_alone_and_its_files_are_not_called_deleted(root, tmp_path):
    recorded = write(root / "Show" / "episode.mkv")
    work = deletion(root, recorded)
    carry_on(work, "take", "hold")
    made = root / "Show" / work.quarantine[0]
    moved = made.rename(tmp_path / "moved")
    made.mkdir(0o700)
    (made / "0").write_bytes(b"theirs")
    assert carry_on(resumed(work)) == "k"
    assert (made / "0").read_bytes() == b"theirs" and on_disk(moved) == {"0": b"recorded"}


@posix_only
def test_the_one_step_move_never_replaces_an_entry(root):
    """The system's own call: ``renameat2`` on Linux, ``renameatx_np`` on macOS."""
    write(root / "a", b"a"), write(root / "b", b"b")
    folder = os.open(root, os.O_RDONLY)
    try:
        with pytest.raises(OSError) as refused:
            filesystem._rename_no_replace("a", folder, "b", folder)
        assert refused.value.errno == errno.EEXIST and on_disk(root) == {"a": b"a", "b": b"b"}
        filesystem._rename_no_replace("a", folder, "c", folder)
    finally:
        os.close(folder)
    assert on_disk(root) == {"b": b"b", "c": b"a"}
    assert sys.platform in {"linux", "darwin"}
