"""Tests for services/extractor.py — archive detection and extraction logic."""
import asyncio
import gzip
import io
import os
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from postprocessors.archive.extractor import (
    Extractor,
    archive_paths_from_downloads,
    find_archives,
    is_archive,
    _suffix,
    _rar_version,
    _seven_zip_type_switches,
    _TAR_7Z_EXTS,
    _TAR_EXTS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_zip(path: Path, content: bytes = b"hello", member: str = "file.txt") -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, content)


def make_tar_gz(path: Path, content: bytes = b"hello") -> None:
    buf = io.BytesIO(content)
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(name="file.txt")
        info.size = len(content)
        buf.seek(0)
        tf.addfile(info, buf)


def make_single_gz(path: Path, content: bytes = b"hello") -> None:
    with gzip.open(path, "wb") as f:
        f.write(content)


def make_rar_header(path: Path, version: int) -> None:
    if version == 5:
        path.write_bytes(b"Rar!\x1a\x07\x01\x00" + b"payload")
    elif version == 4:
        path.write_bytes(b"Rar!\x1a\x07\x00" + b"payload")
    else:
        raise ValueError(version)


def test_rar5_magic_pins_the_rar5_parser(tmp_path):
    archive = tmp_path / "payload.rar"
    make_rar_header(archive, 5)
    assert _rar_version(archive) == 5
    assert _seven_zip_type_switches(archive) == ["-trar5"]


def test_rar4_magic_pins_the_legacy_rar_parser(tmp_path):
    archive = tmp_path / "payload.rar"
    make_rar_header(archive, 4)
    assert _rar_version(archive) == 4
    assert _seven_zip_type_switches(archive) == ["-trar"]


def test_rar_extension_with_invalid_magic_fails_before_parser_selection(tmp_path):
    archive = tmp_path / "payload.rar"
    archive.write_bytes(b"not-a-rar")
    with pytest.raises(ValueError, match="RAR signature mismatch"):
        _seven_zip_type_switches(archive)


from seven_zip_parser_check import FIXTURES, RAR_FIXTURES, crafted_rar_with_xz_zip


@pytest.mark.parametrize("name,switch", [
    ("rar5-single.rar", "-trar5"),
    ("rar5-multi.part1.rar", "-trar5"),
    ("rar4-single.rar", "-trar"),
    ("rar4-multi.rar", "-trar"),
    ("rar4-multi.r00", "-trar"),
    ("rar5-unicode.rar", "-trar5"),
])
def test_real_rar_fixtures_pin_the_parser_their_magic_declares(name, switch):
    assert _seven_zip_type_switches(FIXTURES / name) == [switch]


def test_rar_fixture_set_is_complete():
    names = {p.name for p in FIXTURES.iterdir()}
    assert set(RAR_FIXTURES) <= names
    assert {"rar5-multi.part2.rar", "rar5-multi.part3.rar", "rar4-multi.r00", "rar4-multi.r01"} <= names


def test_rar5_signature_in_front_of_a_zip_reaches_only_the_rar5_parser(tmp_path):
    # R3-1: without -t, 7-Zip's signature search opens this as the ZIP behind
    # the RAR5 magic and decodes its XZ entry. Pinned, only Rar5 may open it.
    archive = tmp_path / "test.rar"
    archive.write_bytes(crafted_rar_with_xz_zip())
    assert _seven_zip_type_switches(archive) == ["-trar5"]


def test_composite_tar_never_reaches_7zip_on_the_base_extractor(tmp_path, monkeypatch):
    import lzma
    from postprocessors.archive import extractor

    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tf:
        info = tarfile.TarInfo("inner.txt")
        info.size = 5
        tf.addfile(info, io.BytesIO(b"inner"))
    archive = tmp_path / "payload.tar.lzma"
    archive.write_bytes(lzma.compress(payload.getvalue(), format=lzma.FORMAT_ALONE))

    def no_seven_zip(name):
        raise AssertionError(f"7-Zip looked up for a composite archive: {name}")

    monkeypatch.setattr(extractor, "_seven_zip_binary", no_seven_zip)
    dest = tmp_path / "out"
    extractor._extract_into_directory(archive, dest)
    assert (dest / "inner.txt").read_bytes() == b"inner"


# ---------------------------------------------------------------------------
# _suffix
# ---------------------------------------------------------------------------

def test_suffix_simple():
    assert _suffix(Path("archive.zip")) == ".zip"
    assert _suffix(Path("archive.tar.gz")) == ".tar.gz"
    assert _suffix(Path("archive.tar.bz2")) == ".tar.bz2"
    assert _suffix(Path("archive.tar.xz")) == ".tar.xz"
    assert _suffix(Path("archive.tar.zst")) == ".tar.zst"
    assert _suffix(Path("archive.tar.lzma")) == ".tar.lzma"
    assert _suffix(Path("archive.tgz")) == ".tgz"
    assert _suffix(Path("archive.7z")) == ".7z"
    assert _suffix(Path("archive.rar")) == ".rar"
    assert _suffix(Path("movie.mkv")) == ".mkv"


def test_suffix_tar_zst_in_tar7z_exts():
    """tar.zst and tar.lzma must be in _TAR_7Z_EXTS (not _TAR_EXTS)."""
    assert ".tar.zst"  in _TAR_7Z_EXTS
    assert ".tar.lzma" in _TAR_7Z_EXTS
    assert ".tar.zst"  not in _TAR_EXTS
    assert ".tar.lzma" not in _TAR_EXTS


def test_is_archive_tar_zst():
    assert is_archive(Path("archive.tar.zst")) is True
    assert is_archive(Path("archive.tar.lzma")) is True
    assert is_archive(Path("archive.tzst")) is True


# ---------------------------------------------------------------------------
# is_archive
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("archive.zip", True),
    ("archive.tar.gz", True),
    ("archive.tgz", True),
    ("archive.tar.bz2", True),
    ("archive.tar.xz", True),
    ("archive.7z", True),
    ("archive.rar", True),
    ("archive.r00", True),   # first multi-part
    ("archive.r01", False),  # subsequent part — skip, only r00 is first
    ("archive.part1.rar", True),   # first part
    ("archive.part01.rar", True),  # first part (zero-padded)
    ("archive.part2.rar", False),  # non-first part → skip
    ("archive.part02.rar", False),
    ("movie.mkv", False),
    ("image.jpg", False),
    ("document.pdf", False),
    ("file.txt", False),
])
def test_is_archive(name, expected):
    assert is_archive(Path(name)) is expected


# ---------------------------------------------------------------------------
# find_archives
# ---------------------------------------------------------------------------

def test_find_archives_finds_zip(tmp_path):
    archive = tmp_path / "test.zip"
    make_zip(archive)
    (tmp_path / "not_an_archive.txt").write_text("hello")
    result = find_archives(tmp_path)
    assert archive in result
    assert len(result) == 1


def test_find_archives_recursive(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    make_zip(sub / "nested.zip")
    result = find_archives(tmp_path)
    assert len(result) == 1
    assert result[0].name == "nested.zip"


def test_find_archives_empty(tmp_path):
    assert find_archives(tmp_path) == []


def test_find_archives_skips_nonexistent(tmp_path):
    result = find_archives(tmp_path / "does_not_exist")
    assert result == []


def test_archive_paths_from_downloads_filters_known_files(tmp_path):
    archive = tmp_path / "archive.zip"
    movie = tmp_path / "movie.mkv"
    non_first_part = tmp_path / "archive.part2.rar"
    archive.write_bytes(b"")
    movie.write_bytes(b"")
    non_first_part.write_bytes(b"")

    result = archive_paths_from_downloads([archive, archive, movie, non_first_part])

    assert result == [archive]


# ---------------------------------------------------------------------------
# Extractor.extract_archive — zip
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_zip(tmp_path):
    archive = tmp_path / "test.zip"
    make_zip(archive, content=b"zip content")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "file.txt").read_bytes() == b"zip content"
    assert stat.S_IMODE((dest / "file.txt").stat().st_mode) & 0o022 == 0


@pytest.mark.asyncio
async def test_extract_zip_rejects_parent_traversal(tmp_path):
    archive = tmp_path / "traversal.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../../escaped.txt", b"not allowed")

    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)

    assert ok is False
    assert "traversal.zip" in msg
    assert not (tmp_path / "escaped.txt").exists()
    assert archive.exists()


@pytest.mark.asyncio
async def test_extract_zip_rejects_symlink_members(tmp_path):
    archive = tmp_path / "symlink.zip"
    member = zipfile.ZipInfo("outside-link")
    member.create_system = 3
    member.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, "../outside")

    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)

    assert ok is False
    assert "symlink.zip" in msg
    assert not (dest / "outside-link").exists()


@pytest.mark.asyncio
async def test_extract_zip_deletes_archive(tmp_path):
    archive = tmp_path / "test.zip"
    make_zip(archive)
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=True)
    assert ok, msg
    assert not archive.exists(), "Archive should be deleted after extraction"


@pytest.mark.asyncio
async def test_extract_zip_keeps_archive_when_disabled(tmp_path):
    archive = tmp_path / "test.zip"
    make_zip(archive)
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert archive.exists(), "Archive should be kept when delete_after=False"


# ---------------------------------------------------------------------------
# Extractor.extract_archive — tar.gz
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_tar_gz(tmp_path):
    archive = tmp_path / "test.tar.gz"
    make_tar_gz(archive, content=b"tar content")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "file.txt").read_bytes() == b"tar content"


# ---------------------------------------------------------------------------
# Extractor.extract_archive — single .gz
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_single_gz(tmp_path):
    archive = tmp_path / "data.bin.gz"
    make_single_gz(archive, content=b"gz single content")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "data.bin").read_bytes() == b"gz single content"


# ---------------------------------------------------------------------------
# Extractor.extract_folder
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_folder_multiple(tmp_path):
    make_zip(tmp_path / "a.zip", b"aaa", member="a.txt")
    make_zip(tmp_path / "b.zip", b"bbb", member="b.txt")
    extractor = Extractor(max_concurrent=2)
    results = await extractor.extract_folder(tmp_path, delete_after=True)
    assert len(results) == 2
    assert all(ok for _, ok, _ in results)
    # Both archives deleted
    assert not (tmp_path / "a.zip").exists()
    assert not (tmp_path / "b.zip").exists()
    assert (tmp_path / "a.txt").read_bytes() == b"aaa"
    assert (tmp_path / "b.txt").read_bytes() == b"bbb"


@pytest.mark.asyncio
async def test_extract_folder_no_archives(tmp_path):
    (tmp_path / "movie.mkv").write_bytes(b"video")
    extractor = Extractor(max_concurrent=1)
    results = await extractor.extract_folder(tmp_path, delete_after=True)
    assert results == []


# ---------------------------------------------------------------------------
# Concurrency limit
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_concurrency_semaphore_respected(tmp_path):
    """Extractor with max_concurrent=1 extracts all archives (serially limited by sem)."""
    for i in range(3):
        make_zip(
            tmp_path / f"archive{i}.zip",
            f"content{i}".encode(),
            member=f"file{i}.txt",
        )
    extractor = Extractor(max_concurrent=1)
    results = await extractor.extract_folder(tmp_path, delete_after=True)
    assert len(results) == 3
    assert all(ok for _, ok, _ in results)


@pytest.mark.asyncio
async def test_concurrency_parallel(tmp_path):
    """Tasks are created with asyncio.create_task so they run concurrently."""
    for i in range(3):
        make_zip(
            tmp_path / f"p{i}.zip",
            f"data{i}".encode(),
            member=f"parallel{i}.txt",
        )

    extractor = Extractor(max_concurrent=3)
    results = await extractor.extract_folder(tmp_path, delete_after=False)
    assert len(results) == 3
    assert all(ok for _, ok, _ in results)


# ---------------------------------------------------------------------------
# update_max_concurrent
# ---------------------------------------------------------------------------

def test_update_max_concurrent():
    extractor = Extractor(max_concurrent=2)
    extractor.update_max_concurrent(5)
    # Semaphore value should reflect new limit
    # asyncio.Semaphore doesn't expose its initial value but we can check _value
    assert extractor._sem._value == 5


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_nonexistent_archive(tmp_path):
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(
        tmp_path / "nope.zip", tmp_path / "out", delete_after=False
    )
    assert not ok
    assert "nope.zip" in msg


@pytest.mark.asyncio
async def test_extract_corrupt_zip(tmp_path):
    archive = tmp_path / "bad.zip"
    archive.write_bytes(b"this is not a zip file at all")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert not ok
    assert "bad.zip" in msg


@pytest.mark.asyncio
async def test_extract_tar_bz2(tmp_path):
    """tar.bz2 extraction via Python tarfile."""
    import io, tarfile as tf_mod
    buf = io.BytesIO(b"bz2 content")
    archive = tmp_path / "test.tar.bz2"
    with tf_mod.open(archive, "w:bz2") as tf:
        info = tf_mod.TarInfo(name="bz2file.txt")
        info.size = len(b"bz2 content")
        buf.seek(0)
        tf.addfile(info, buf)
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "bz2file.txt").read_bytes() == b"bz2 content"


@pytest.mark.asyncio
async def test_extract_tar_xz(tmp_path):
    """tar.xz extraction via Python tarfile."""
    import io, tarfile as tf_mod
    buf = io.BytesIO(b"xz content")
    archive = tmp_path / "test.tar.xz"
    with tf_mod.open(archive, "w:xz") as tf:
        info = tf_mod.TarInfo(name="xzfile.txt")
        info.size = len(b"xz content")
        buf.seek(0)
        tf.addfile(info, buf)
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "xzfile.txt").read_bytes() == b"xz content"


@pytest.mark.asyncio
async def test_extract_single_bz2(tmp_path):
    """Single-file .bz2 (not .tar.bz2)."""
    import bz2
    archive = tmp_path / "data.bin.bz2"
    with bz2.open(archive, "wb") as f:
        f.write(b"bz2 single content")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "data.bin").read_bytes() == b"bz2 single content"


@pytest.mark.asyncio
async def test_extract_single_xz(tmp_path):
    """Single-file .xz (not .tar.xz)."""
    import lzma
    archive = tmp_path / "data.bin.xz"
    with lzma.open(archive, "wb") as f:
        f.write(b"xz single content")
    dest = tmp_path / "out"
    extractor = Extractor(max_concurrent=1)
    ok, msg = await extractor.extract_archive(archive, dest, delete_after=False)
    assert ok, msg
    assert (dest / "data.bin").read_bytes() == b"xz single content"
