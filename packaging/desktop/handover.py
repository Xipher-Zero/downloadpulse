#!/usr/bin/env python3
"""The platforms' builds, for the handover of Desktop Artifacts: each taken from its own build job, or not at all.

    python3 -I packaging/desktop/handover.py <directory> <platform>...      platform: macos, windows, linux

Any job of a run may add an artifact to it, or replace another job's under the same name. So an artifact's name and
what it says of itself prove nothing. What does: a job's outputs, which GitHub takes from that job alone. Each build
job hands over the id and the SHA-256 of the archive it uploaded; an artifact's id is never used again, and the bytes
are checked against that digest. This takes exactly that id (NEEDS is the workflow's `needs`), and refuses the build unless

  * its job succeeded, and GitHub's record of the id names this run, this commit, the build's name and that digest;
  * the archive downloaded has that digest;
  * the archive holds the platform's own files, all of them and nothing else, as plain files.

A deleted or replaced artifact has another id, or none: the handover fails, it takes no substitute. What this does not
hold: a build job that is itself hostile hands over a false build of its own platform.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

BUILDS = {"macos": "macos-arm64", "windows": "windows-x64", "linux": "linux-x64"}
INSTALLER = {"macos": "macos-arm64.dmg", "windows": "windows-x64.exe", "linux": "linux-x86_64.flatpak"}
EVERY = ("SHA256SUMS", "BUILD-INFO.json", "RESULTS.txt", "COMMIT", "RUN")
MORE = {"macos": (), "windows": ("PREREQUISITES.txt", "TOOLCHAIN.txt"), "linux": ("flatpak-first-run.png",)}
# rsync's and the MSYS2 runtime's sources, whose number follows the recipe: two lists, and files in two folders.
WINDOWS_SOURCES = ("windows-sources/SOURCES", "windows-sources/PACKAGES")
WINDOWS_SOURCE = re.compile(r"windows-sources/(rsync|msys2)/[A-Za-z0-9][A-Za-z0-9._+~-]*")


class Refused(Exception):
    pass


def need(fact: bool, words: str) -> None:
    if not fact:
        raise Refused(words)


def from_job(needs: dict, platform: str) -> tuple[int, str]:
    """The id and digest the platform's own build job handed over."""
    job = needs.get(f"desktop-{platform}") or {}
    need(job.get("result") == "success", f"{platform}: its build did not pass ({job.get('result')})")
    outputs = job.get("outputs") or {}
    number, digest = outputs.get("artifact-id") or "", outputs.get("artifact-digest") or ""
    need(re.fullmatch(r"[1-9][0-9]{0,19}", number) is not None, f"{platform}: its job handed over no artifact id")
    need(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, f"{platform}: its job handed over no digest")
    return int(number), digest


def check_record(record: dict, platform: str, number: int, digest: str, run: int, commit: str) -> None:
    """GitHub's record of the artifact with this id."""
    origin = record.get("workflow_run") or {}
    need(record.get("id") == number, f"{platform}: GitHub answered about another artifact")
    need(record.get("name") == f"desktop-intermediate-{BUILDS[platform]}-{commit}",
         f"{platform}: artifact {number} is {record.get('name')!r}")
    need(origin.get("id") == run, f"{platform}: artifact {number} is another run's")
    need(origin.get("head_sha") == commit, f"{platform}: artifact {number} is another commit's")
    need(record.get("expired") is False, f"{platform}: artifact {number} is gone")
    need(record.get("digest") == f"sha256:{digest}", f"{platform}: GitHub has another digest than the build job")


def check_names(infos: list[zipfile.ZipInfo], platform: str, version: str) -> None:
    """Exactly the platform's files: so no other platform's, no path outside, no link, no name twice."""
    names = [info.filename for info in infos]
    need(len(names) == len(set(names)), f"{platform}: a name is in the archive twice")
    for info in infos:
        kind = stat.S_IFMT(info.external_attr >> 16)
        need(kind in (0, stat.S_IFREG) and not info.is_dir(), f"{platform}: {info.filename!r} is not a plain file")
    wanted = {f"{platform}/{name}" for name in (f"DownloadPulse-{version}-{INSTALLER[platform]}", *EVERY, *MORE[platform])}
    found = set(names)
    if platform == "windows":
        wanted |= set(WINDOWS_SOURCES)
        sources = {name for name in found if WINDOWS_SOURCE.fullmatch(name)}
        for folder in ("rsync", "msys2"):
            need(any(name.split("/")[1] == folder for name in sources), f"windows: no {folder} sources")
        wanted |= sources
    need(not wanted - found, f"{platform}: missing {sorted(wanted - found)}")
    need(not found - wanted, f"{platform}: unexpected {sorted(found - wanted)}")


def take(archive: Path, platform: str, digest: str, version: str, run: int, commit: str, into: Path) -> None:
    """The archive's files under ``into``, once it is the one the build job named."""
    with open(archive, "rb") as handle:
        actual = hashlib.file_digest(handle, "sha256").hexdigest()
    need(actual == digest, f"{platform}: the archive's SHA-256 is {actual}, its build job named {digest}")
    with zipfile.ZipFile(archive) as bundle:
        infos = bundle.infolist()
        check_names(infos, platform, version)
        need(bundle.read(f"{platform}/COMMIT").decode().strip() == commit, f"{platform}: built from another commit")
        need(bundle.read(f"{platform}/RUN").decode().strip() == str(run), f"{platform}: built in another run")
        for top in {info.filename.split("/")[0] for info in infos}:
            need(not (into / top).exists(), f"{platform}: {top} is there already")
        bundle.extractall(into)


def github(path: str, to: Path | None = None) -> dict | None:
    """``gh api``, with the job's GH_TOKEN: an answer, or a file."""
    command = ["gh", "api", path]
    if to is None:
        return json.loads(subprocess.run(command, check=True, stdout=subprocess.PIPE).stdout)
    with open(to, "wb") as handle:
        subprocess.run(command, check=True, stdout=handle)
    return None


def main(arguments: list[str]) -> int:
    into, platforms = Path(arguments[0]), arguments[1:]
    need(bool(platforms) and set(platforms) <= set(BUILDS) and len(set(platforms)) == len(platforms), "which platforms?")
    needs, commit = json.loads(os.environ["NEEDS"]), os.environ["GITHUB_SHA"]
    run, artifacts = int(os.environ["GITHUB_RUN_ID"]), f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts"
    version = Path("VERSION").read_text(encoding="utf-8").strip()
    into.mkdir(parents=True, exist_ok=True)
    for platform in platforms:
        number, digest = from_job(needs, platform)
        check_record(github(f"{artifacts}/{number}"), platform, number, digest, run, commit)
        with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as own:
            archive = Path(own) / f"{platform}.zip"
            github(f"{artifacts}/{number}/zip", archive)
            take(archive, platform, digest, version, run, commit, into)
        print(f"{platform}: artifact {number} of its own build job, sha256 {digest}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Refused as refusal:
        sys.exit(f"::error::Not handed over. {refusal}")
