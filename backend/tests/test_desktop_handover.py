"""The handover takes each platform's build from its own build job (packaging/desktop/handover.py)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("dp_handover", ROOT / "packaging" / "desktop" / "handover.py")
handover = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handover)

SHA, RUN = "a" * 40, 4711
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
SOURCES = ("windows-sources/SOURCES", "windows-sources/PACKAGES", "windows-sources/rsync/PKGBUILD",
           "windows-sources/msys2/rsync-3.5.2-1.src.tar.zst")


def _files(platform: str, commit: str = SHA, run: int = RUN) -> dict[str, bytes]:
    names = (f"DownloadPulse-{VERSION}-{handover.INSTALLER[platform]}", *handover.EVERY, *handover.MORE[platform])
    files = {f"{platform}/{name}": f"{platform} {name}".encode() for name in names}
    files |= {f"{platform}/COMMIT": f"{commit}\n".encode(), f"{platform}/RUN": f"{run}\n".encode()}
    return files | ({name: name.encode() for name in SOURCES} if platform == "windows" else {})


class GitHub:
    """The artifacts of one run as GitHub keeps them: a new id for each upload, also one that replaces a name."""

    def __init__(self, where: Path):
        self.where, self.records = where, {}

    def upload(self, platform: str, files: dict[str, bytes] | None = None, *, extra=(), run=RUN, commit=SHA) -> dict:
        number, path = 100 + len(self.records), self.where / f"{100 + len(self.records)}.zip"
        with zipfile.ZipFile(path, "w") as bundle:
            for name, data in (_files(platform) if files is None else files).items():
                bundle.writestr(name, data)
            for info, data in extra:
                bundle.writestr(info, data)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        name = f"desktop-intermediate-{handover.BUILDS[platform]}-{SHA}"
        self.records[number] = {"id": number, "name": name, "expired": False, "digest": f"sha256:{digest}",
                                "workflow_run": {"id": run, "head_sha": commit}}
        return {"result": "success", "outputs": {"artifact-id": str(number), "artifact-digest": digest}}

    def __call__(self, path: str, to: Path | None = None):
        number = int(path.removesuffix("/zip").rsplit("/", 1)[1])
        if number not in self.records:
            raise handover.Refused("HTTP 404")                    # as gh ends with an error
        if to is None:
            return self.records[number]
        to.write_bytes((self.where / f"{number}.zip").read_bytes())
        return None


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "zips").mkdir()
    github = GitHub(tmp_path / "zips")
    needs = {"inputs": {"result": "success", "outputs": {}},
             **{f"desktop-{platform}": github.upload(platform) for platform in handover.BUILDS}}
    monkeypatch.setattr(handover, "github", github)
    monkeypatch.chdir(ROOT)
    for key, value in {"GITHUB_SHA": SHA, "GITHUB_RUN_ID": str(RUN), "GITHUB_REPOSITORY": "o/r", "RUNNER_TEMP": str(tmp_path)}.items():
        monkeypatch.setenv(key, value)

    def run(*platforms: str) -> dict[str, bytes]:
        monkeypatch.setenv("NEEDS", json.dumps(needs))
        into = tmp_path / "desktop-build"
        assert handover.main([str(into), *platforms]) == 0
        return {str(path.relative_to(into)): path.read_bytes() for path in into.rglob("*") if path.is_file()}
    run.github, run.needs = github, needs
    return run


def test_the_complete_set_and_each_platform_alone_get_exactly_their_builds_files(world):
    assert world("macos", "windows", "linux") == _files("macos") | _files("windows") | _files("linux")


@pytest.mark.parametrize("platform", list(handover.BUILDS))
def test_one_platform_alone_gets_its_own_files_and_needs_no_other_build(world, platform):
    for other in set(handover.BUILDS) - {platform}:
        del world.needs[f"desktop-{other}"]
    assert world(platform) == _files(platform)


def test_an_artifact_another_job_adds_under_a_like_name_is_never_taken(world):
    """What the old handover merged in: another job's artifact with the Windows installer and its own checksums."""
    false = {name: b"false" for name in _files("windows")}
    world.github.upload("windows", false)
    assert world("macos", "windows", "linux")[f"windows/DownloadPulse-{VERSION}-windows-x64.exe"] != b"false"


def test_a_replaced_artifact_is_refused_not_taken(world):
    del world.github.records[int(world.needs["desktop-windows"]["outputs"]["artifact-id"])]
    world.github.upload("windows", {name: b"false" for name in _files("windows")})      # the same name, a new id
    with pytest.raises(handover.Refused, match="404"):
        world("windows")


def test_a_build_carrying_another_platforms_files_is_refused(world):
    world.needs["desktop-macos"] = world.github.upload("macos", _files("macos") | _files("windows"))
    with pytest.raises(handover.Refused, match="macos: unexpected"):
        world("macos", "windows", "linux")


def test_one_platforms_id_in_place_of_anothers_is_refused(world):
    world.needs["desktop-windows"] = world.needs["desktop-macos"]
    with pytest.raises(handover.Refused, match="windows: artifact .* is 'desktop-intermediate-macos"):
        world("windows")


@pytest.mark.parametrize("change, words", [
    ({"result": "failure"}, "did not pass"), ({"result": "skipped"}, "did not pass"),
    ({"outputs": {}}, "no artifact id"), ({"outputs": {"artifact-id": "1; ls", "artifact-digest": "0" * 64}}, "no artifact id"),
    ({"outputs": {"artifact-id": "100", "artifact-digest": ""}}, "no digest"),
    ({"outputs": {"artifact-id": "100", "artifact-digest": "0" * 64}}, "another digest"),
    ({"outputs": {"artifact-id": "999", "artifact-digest": "0" * 64}}, "404")])
def test_a_failed_build_a_missing_id_and_a_wrong_digest_are_refused(world, change, words):
    world.needs["desktop-macos"] = world.needs["desktop-macos"] | change
    with pytest.raises(handover.Refused, match=words):
        world("macos")


def test_the_downloaded_bytes_are_checked_and_not_only_githubs_record(world):
    number = world.needs["desktop-linux"]["outputs"]["artifact-id"]
    with zipfile.ZipFile(world.github.where / f"{number}.zip", "a") as bundle:
        bundle.comment = b"other bytes, the same files"
    with pytest.raises(handover.Refused, match="linux: the archive's SHA-256 is"):
        world("linux")


@pytest.mark.parametrize("record, words", [({"run": 1}, "another run's"), ({"commit": "b" * 40}, "another commit's")])
def test_another_runs_or_commits_artifact_is_refused(world, record, words):
    world.needs["desktop-macos"] = world.github.upload("macos", **record)
    with pytest.raises(handover.Refused, match=words):
        world("macos")


@pytest.mark.parametrize("files, words", [(_files("macos", commit="b" * 40), "another commit"), (_files("macos", run=1), "another run")])
def test_a_build_stamped_with_another_commit_or_run_is_refused(world, files, words):
    world.needs["desktop-macos"] = world.github.upload("macos", files)
    with pytest.raises(handover.Refused, match=words):
        world("macos")


def _link(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


@pytest.mark.parametrize("platform, drop, extra, words", [
    ("macos", "macos/SHA256SUMS", [], "missing"), ("windows", "windows-sources/SOURCES", [], "missing"),
    ("windows", "windows-sources/rsync/PKGBUILD", [], "no rsync sources"),
    ("linux", None, [("linux/more.txt", b"")], "unexpected"), ("macos", None, [("macos/../../outside", b"")], "unexpected"),
    ("macos", None, [("/etc/outside", b"")], "unexpected"), ("macos", None, [("macos/", b"")], "not a plain file"),
    ("windows", None, [("windows-sources/rsync/../../../outside", b"")], "unexpected"),
    ("macos", "macos/RESULTS.txt", [(_link("macos/RESULTS.txt"), b"/etc/passwd")], "not a plain file"),
    ("macos", None, [("macos/COMMIT", SHA.encode())], "twice")])
@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_missing_and_unexpected_files_paths_outside_and_links_are_refused(world, tmp_path, platform, drop, extra, words):
    files = {name: data for name, data in _files(platform).items() if name != drop}
    world.needs[f"desktop-{platform}"] = world.github.upload(platform, files, extra=extra)
    with pytest.raises(handover.Refused, match=words):
        world(platform)
    assert not list((tmp_path / "desktop-build").iterdir())        # nothing was unpacked
