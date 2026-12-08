"""7-Zip parser pinning: archives built for the check, and a real-binary check.

``crafted_rar_with_xz_zip`` builds the R3-1 confusion archive: a RAR5
signature followed by a ZIP whose one entry uses method 95 (XZ). An unpinned
7-Zip opens it as that ZIP and runs its XZ decoder (CVE-2026-14266's); a
pinned RAR5 parser refuses it.

Run as a script, it drives DownloadPulse's OWN extraction path (the
``SecureExtractor`` one, ``secure._extract_secure_sync``) against a real
7-Zip, with ``PATH`` holding only the given tools directory -- as the desktop
supervisor puts the bundled tools first -- on every desktop platform:

    python -I seven_zip_parser_check.py <backend-dir> <tools-dir> <work-dir>

It prints one PASS/FAIL line per case and exits non-zero on any failure.
"""
from __future__ import annotations

import lzma
import os
import struct
import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
CRAFTED_PAYLOAD = b"reached through the XZ decoder\n"
MULTI_PAYLOAD = bytes((i * 7 + 3) % 251 for i in range(6000))
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "seven_zip"

# Fixture file -> (member name, expected bytes). Multi-volume sets are named by
# their first volume; the other volumes sit beside it.
RAR_FIXTURES = {
    "rar5-single.rar": ("rar5.txt", b"hello from a RAR5 archive\n"),
    "rar5-multi.part1.rar": ("rar5-multi.bin", MULTI_PAYLOAD),
    "rar4-single.rar": ("rar4.txt", b"hello from a RAR4 archive\n"),
    "rar4-multi.rar": ("rar4-multi.bin", MULTI_PAYLOAD),
}


def xz_zip(name: str = "payload.txt", payload: bytes = CRAFTED_PAYLOAD) -> bytes:
    """A one-entry ZIP whose entry is compressed with method 95 (XZ)."""
    data = lzma.compress(payload, format=lzma.FORMAT_XZ)
    raw = name.encode()
    crc = zlib.crc32(payload)
    local = struct.pack(
        "<IHHHHHIIIHH", 0x04034B50, 63, 0, 95, 0, 0x5A21, crc, len(data), len(payload), len(raw), 0
    ) + raw + data
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII", 0x02014B50, 63, 63, 0, 95, 0, 0x5A21, crc, len(data), len(payload),
        len(raw), 0, 0, 0, 0, 0o100644 << 16, 0,
    ) + raw
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(central), len(local), 0)
    return local + central + end


def crafted_rar_with_xz_zip() -> bytes:
    """RAR5 signature, 64 filler bytes, then the XZ ZIP (V1's repro shape)."""
    return RAR5_MAGIC + bytes(range(64)) + xz_zip()


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def main(backend: Path, tools: Path, work: Path) -> int:
    os.environ["PATH"] = str(tools)
    sys.path.insert(0, str(backend))
    from postprocessors.archive.secure import _extract_secure_sync

    seven = next((tools / n for n in ("7z.exe", "7z", "7za.exe", "7za", "7zz") if (tools / n).exists()), None)
    if seven is None:
        print(f"FAIL no 7-Zip in {tools}")
        return 1
    banner = subprocess.run([str(seven)], capture_output=True, text=True).stdout
    print("7-Zip:", next((line for line in banner.splitlines() if line.startswith("7-Zip")), "?"))
    work.mkdir(parents=True, exist_ok=True)
    failures = 0

    def report(ok: bool, name: str, detail: str) -> None:
        nonlocal failures
        failures += 0 if ok else 1
        print(("PASS" if ok else "FAIL"), name, detail)

    def case_dir(name: str) -> Path:
        path = work / name
        path.mkdir()
        return path

    # 1. The confusion archive: refused, or nothing extracted through XZ.
    d = case_dir("crafted")
    archive = d / "test.rar"
    archive.write_bytes(crafted_rar_with_xz_zip())
    out = d / "out"
    try:
        _extract_secure_sync(archive, out)
        error = ""
    except Exception as exc:  # noqa: BLE001 -- the refusal is the expected result
        error = f"{type(exc).__name__}: {str(exc)[:120]}"
    extracted = _files(out) if out.exists() else {}
    report(not extracted, "crafted-rar5+xz-zip", f"refused ({error})" if not extracted else f"EXTRACTED {sorted(extracted)}")

    # 2. Real RAR4/RAR5, single and multi-volume (old .rNN and new .partN naming).
    for first, (member, expected) in RAR_FIXTURES.items():
        d = case_dir(first.replace(".", "_"))
        stem = first.split(".part")[0].rsplit(".", 1)[0]
        for volume in FIXTURES.glob(stem + ".*"):
            (d / volume.name).write_bytes(volume.read_bytes())
        out = d / "out"
        try:
            _extract_secure_sync(d / first, out)
            got = _files(out)
            report(got == {member: expected}, first, f"{sorted(got)}")
        except Exception as exc:  # noqa: BLE001
            report(False, first, f"{type(exc).__name__}: {str(exc)[:160]}")

    # 3. ZIP (Python's validated path) and 7z (pinned -t7z), built here.
    d = case_dir("zip")
    with zipfile.ZipFile(d / "plain.zip", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zip.txt", b"hello from a ZIP archive\n")
    try:
        got = (_extract_secure_sync(d / "plain.zip", d / "out"), _files(d / "out"))[1]
        report(got == {"zip.txt": b"hello from a ZIP archive\n"}, "plain.zip", f"{sorted(got)}")
    except Exception as exc:  # noqa: BLE001
        report(False, "plain.zip", f"{type(exc).__name__}: {exc}")

    d = case_dir("sevenz")
    (d / "src").mkdir()
    (d / "src" / "sevenz.txt").write_bytes(b"hello from a 7z archive\n")
    subprocess.run([str(seven), "a", "-t7z", str(d / "plain.7z"), "sevenz.txt"], cwd=d / "src",
                   check=True, capture_output=True)
    try:
        _extract_secure_sync(d / "plain.7z", d / "out")
        got = _files(d / "out")
        report(got == {"sevenz.txt": b"hello from a 7z archive\n"}, "plain.7z", f"{sorted(got)}")
    except Exception as exc:  # noqa: BLE001
        report(False, "plain.7z", f"{type(exc).__name__}: {exc}")

    # 4. A destination whose path holds '*' (POSIX only; Windows forbids it):
    #    7-Zip must not move the output out of DownloadPulse's staging directory.
    if os.name == "posix":
        d = case_dir("star")
        dest = d / "dl*dir"
        (d / "rar5-single.rar").write_bytes((FIXTURES / "rar5-single.rar").read_bytes())
        try:
            _extract_secure_sync(d / "rar5-single.rar", dest)
            error = ""
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {str(exc)[:120]}"
        inside = _files(dest)
        outside = sorted(k for k in _files(d) if not k.startswith("dl*dir/") and k != "rar5-single.rar")
        report(inside == {"rar5.txt": b"hello from a RAR5 archive\n"} and not outside, "asterisk-destination",
               f"inside={sorted(inside)} outside={outside} {error}")

    print("RESULT", "PASS" if failures == 0 else f"FAIL ({failures})")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()))
