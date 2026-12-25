"""The self-hosted Mac build runner (packaging/ci-runner/macos): which jobs it admits, on GitHub's own record alone,
and that its supervisor removes only what the runner account owns. simulate.py beside it, run in a container, has
the whole cycle with a real second account; macOS's own behaviour is proved only on the Mac (README.md)."""
import copy
import importlib.util
import json
import os
import plistlib
import re
import signal
import subprocess
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "packaging" / "ci-runner" / "macos"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


gate, supervisor = _load("dp_runner_admit"), _load("dp_runner_supervisor")
POLICY = json.loads((FOLDER / "admission.json").read_text())
CONFIG = json.loads((FOLDER / "config.json").read_text())
SHA = "a" * 40
REPORTED = {"GITHUB_RUN_ID": "77", "GITHUB_REF": "refs/heads/1.0.20", "GITHUB_SHA": SHA}


def _record():
    run = {"id": 77, "run_attempt": 1, "path": ".github/workflows/desktop-artifacts.yml", "event": "push", "head_branch": "1.0.20",
           "head_sha": SHA, "repository": {"id": 1466334348}, "head_repository": {"id": 1466334348}}
    job = {"run_id": 77, "run_attempt": 1, "name": "Desktop (macos-arm64)", "status": "in_progress", "runner_id": 21, "head_sha": SHA}
    other = {**job, "name": "Desktop (linux-x64)", "runner_id": 1000039345}
    return {"run": run, "jobs": [other, job], "branch": {"ref": "refs/heads/1.0.20"}}


def _admit(record, reported=REPORTED):
    asked = []

    def read(url):
        asked.append(url)
        if url.endswith("/actions/runs/77"):
            return record["run"]
        if "/jobs?" in url:
            return {"total_count": len(record["jobs"]), "jobs": record["jobs"]}
        if record["branch"] is None:
            raise OSError("404")
        return record["branch"]
    return gate.admit(POLICY, reported, read, lambda _seconds: None), asked


def test_a_release_branchs_desktop_job_on_this_runner_is_admitted_from_githubs_record():
    for event in ("push", "workflow_dispatch"):
        record = _record()
        record["run"]["event"] = event
        admitted, asked = _admit(record)
        assert "Desktop (macos-arm64) of run 77/1" in admitted
        assert all(url.startswith("https://api.github.com/repositories/1466334348/") for url in asked)


@pytest.mark.parametrize("where, change", [
    ("run", {"path": ".github/workflows/other.yml"}),            # another workflow, whatever it calls itself
    ("run", {"event": "pull_request"}), ("run", {"event": "pull_request_target"}), ("run", {"event": "schedule"}),
    ("run", {"head_branch": "main"}), ("run", {"head_branch": "1.0.20-test"}), ("run", {"head_branch": None}),
    ("run", {"head_repository": {"id": 5}}), ("run", {"head_repository": None}), ("run", {"repository": {"id": 5}}),
    ("run", {"head_sha": "b" * 40}), ("run", {"id": 78}), ("run", {"run_attempt": 2}),
    ("job", {"runner_id": 22}), ("job", {"runner_id": None}), ("job", {"status": "completed"}), ("job", {"status": "queued"}),
    ("job", {"name": "Another job"}), ("job", {"head_sha": "b" * 40}), ("job", {"run_id": 78}),
    ("branch", None), ("branch", {"ref": "refs/heads/1.0.20-other"}),
])
def test_any_other_record_refuses(where, change):
    record = _record()
    if where == "branch":
        record["branch"] = change
    else:
        (record["run"] if where == "run" else record["jobs"][1]).update(change)
    with pytest.raises(Exception):
        _admit(record)


def test_the_runners_report_alone_admits_nothing_and_a_tag_named_like_a_branch_is_refused():
    for change in ({"GITHUB_RUN_ID": ""}, {"GITHUB_RUN_ID": "77/../78"}, {"GITHUB_REF": "refs/tags/1.0.20"}, {"GITHUB_SHA": "b" * 40}):
        with pytest.raises(Exception):
            _admit(_record(), {**REPORTED, **change})
    twice = _record()
    twice["jobs"].append(copy.deepcopy(twice["jobs"][1]))
    with pytest.raises(gate.Refused):
        _admit(twice)

    def silent(_url):
        raise OSError("no network")
    with pytest.raises(OSError):
        gate.admit(POLICY, REPORTED, silent, lambda _seconds: None)


def test_a_record_that_comes_late_is_waited_for_and_no_longer():
    record, waits = _record(), []
    record["jobs"][1]["status"] = "queued"

    def pause(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            record["jobs"][1]["status"] = "in_progress"
    read = lambda url: record["run"] if url.endswith("/77") else {"total_count": 2, "jobs": record["jobs"]} if "/jobs?" in url else record["branch"]
    assert gate.admit(POLICY, REPORTED, read, pause)
    assert len(waits) == 2


def test_a_definite_no_is_not_asked_again():
    record, waits = _record(), []
    record["run"]["event"] = "pull_request"
    with pytest.raises(gate.Refused):
        gate.admit(POLICY, REPORTED, lambda url: record["run"] if url.endswith("/77") else {"total_count": 2, "jobs": record["jobs"]}
                   if "/jobs?" in url else record["branch"], waits.append)
    assert waits == []


def test_a_refusal_ends_the_process_that_would_run_the_later_steps(tmp_path):
    # Not installed here, so the check cannot answer: a refusal. The runner goes on to always() steps after a failed hook.
    assert not (supervisor.CONFIG.parent / "dp_runner_admit.py").exists()
    ran = tmp_path / "always-step"
    worker = subprocess.run([sys.executable, "-c", f"import subprocess; subprocess.run(['bash', '-e', {str(FOLDER / 'admit.sh')!r}]); open({str(ran)!r}, 'w')"],
                            capture_output=True, text=True, timeout=30)
    assert worker.returncode == -signal.SIGKILL and not ran.exists()
    assert "This Mac does not run this job" in worker.stdout


def test_another_users_entry_in_the_accounts_folder_is_a_finding(tmp_path, monkeypatch):
    planted = tmp_path / "home" / ".zshenv"
    planted.parent.mkdir()
    planted.write_text("")
    real = os.stat_result
    facts = planted.lstat()
    foreign = real((*facts[:4], facts.st_uid + 1, *facts[5:]))
    scan = os.scandir

    class Entry:
        name, path = planted.name, str(planted)
        stat = staticmethod(lambda follow_symlinks: foreign)

    class Listing(list):
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None
    monkeypatch.setattr(supervisor.os, "scandir", lambda folder: Listing([Entry]) if folder == str(planted.parent) else scan(folder))
    with pytest.raises(supervisor.Unclean, match="another user"):
        supervisor.owned({"path": str(planted.parent)}, os.getuid())


def test_only_the_accounts_own_locks_are_lifted_folders_first(monkeypatch):
    # Linux has no such flags: what macOS does with them is proved on the Mac.
    flags = {"/p": stat.UF_IMMUTABLE | stat.UF_HIDDEN, "/p/f": stat.UF_APPEND, "/p/g": stat.UF_HIDDEN}
    changed = []
    monkeypatch.setattr(supervisor, "entries", lambda _place, _uid: [("/p/g", False, False), ("/p/f", False, False), ("/p", True, True)])
    monkeypatch.setattr(supervisor.os, "lstat", lambda path: SimpleNamespace(st_flags=flags[path]))
    monkeypatch.setattr(supervisor.os, "lchflags", lambda path, value: changed.append((path, value)), raising=False)
    supervisor.unlock({}, 502)
    assert changed == [("/p", stat.UF_HIDDEN), ("/p/f", 0)]


def test_the_policy_is_the_one_workflow_job_that_runs_on_the_mac():
    using = [path.name for path in (ROOT / ".github" / "workflows").glob("*.yml")
             if re.search(r"(?<!-)self-hosted(?!-)", path.read_text(encoding="utf-8"))]   # not --deny-self-hosted-runners
    assert [f".github/workflows/{name}" for name in using] == POLICY["workflows"]
    workflow = yaml.safe_load((ROOT / POLICY["workflows"][0]).read_text(encoding="utf-8"))
    assert workflow["jobs"]["desktop"]["name"] == "Desktop (${{ matrix.name }})" and POLICY["jobs"] == ["Desktop (macos-arm64)"]
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == set(POLICY["events"])
    assert all(re.fullmatch(POLICY["branches"], branch) for branch in triggers["push"]["branches"])
    # The job's own limit fits the supervisor's.
    assert workflow["jobs"]["desktop"]["timeout-minutes"] < CONFIG["job_minutes"]


def test_only_the_accounts_own_entries_are_found_and_links_are_never_followed(tmp_path):
    outside, place = tmp_path / "outside", tmp_path / "place"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "file").write_text("kept")
    (place / "a" / "b").mkdir(parents=True)
    (place / "a" / "b" / "file").write_text("")
    (place / "link").symlink_to(outside / "folder")
    found = supervisor.owned({"path": str(place)}, os.getuid())
    assert {Path(path).relative_to(place).as_posix() for path, _ in found} == {"a", "a/b", "a/b/file", "link"}
    assert supervisor.owned({"path": str(place)}, os.getuid() + 1) == []
    assert supervisor.owned({"path": str(tmp_path / "absent")}, os.getuid()) == []
    assert {Path(path).name for path, _ in supervisor.owned({"path": str(place), "keep": 1}, os.getuid())} == {"b", "file", "link"}
    for path, folder in found:
        supervisor.remove(path, folder)
    assert list(place.iterdir()) == [] and (outside / "folder" / "file").read_text() == "kept"
    with pytest.raises(supervisor.Unclean):
        supervisor.owned({"path": str(outside / "folder" / "file")}, os.getuid())


def test_the_service_is_roots_and_the_hook_takes_nothing_else_from_the_job():
    service = plistlib.loads((FOLDER / "net.downloadpulse.ci-runner.plist").read_bytes())
    assert "UserName" not in service and service["KeepAlive"] == {"SuccessfulExit": False}
    assert service["ProgramArguments"] == ["/usr/bin/python3", "-I", str(supervisor.CONFIG.parent / "dp_runner_supervisor.py"), "run"]
    hook = (FOLDER / "admit.sh").read_text()
    assert "/usr/bin/env -i " in hook and set(re.findall(r"\$\{(\w+):-\}", hook)) == set(REPORTED)
    assert os.access(FOLDER / "admit.sh", os.X_OK)
    assert not any(place["path"].startswith(("/System", "/bin", "/usr/bin")) or place["path"] in ("/", "/Users", "/Library", "/private/var")
                   for place in CONFIG["places"])
