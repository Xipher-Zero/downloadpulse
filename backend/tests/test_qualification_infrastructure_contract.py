"""Qualification infrastructure contract and classifier self-tests.

Enforces docs/internal/QUALIFICATION_DETERMINISM.md mechanically: exactly one classifier and one
registry, both workflows delegate to the classifier, no retry-until-green anywhere, a bounded
diagnostic budget, an explicit fail-closed anchor, an exact classification set, and the full
classification behavior matrix.
"""

from __future__ import annotations

import ast
import datetime
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
QUALIFICATION = ROOT / ".github" / "qualification"
CLASSIFIER_PATH = QUALIFICATION / "failure_classifier.py"
REGISTRY_PATH = QUALIFICATION / "known_flakes.json"
WORKFLOWS = ROOT / ".github" / "workflows"
TESTS_WORKFLOW = WORKFLOWS / "tests.yml"
BROWSER_WORKFLOW = WORKFLOWS / "browser-runtime.yml"
DOC = ROOT / "docs" / "internal" / "QUALIFICATION_DETERMINISM.md"

spec = importlib.util.spec_from_file_location("failure_classifier", CLASSIFIER_PATH)
fc = importlib.util.module_from_spec(spec)
sys.modules["failure_classifier"] = fc
spec.loader.exec_module(fc)

CANDIDATE = "c" * 40
ANCHOR = "a" * 40
TODAY = datetime.date(2026, 9, 19)
SEP = fc.CASE_SEPARATOR


# --------------------------------------------------------------------------------------
# Result builders (synthetic Playwright JSON and pytest junit XML).
# --------------------------------------------------------------------------------------
def pw_error(header: str, code_line: str, *, call_log: str = "waiting for locator") -> dict:
    return {
        "message": f"Error: {header}\n\nCall log:\n  - {call_log}\n     19 × locator resolved",
        "snippet": f"  335 |   before();\n> 336 |   {code_line}\n      |   ^",
    }


def pw_doc(cases: list[tuple[str, str, dict | None]], *, root: str = "/home/runner/work/downloadpulse/downloadpulse/frontend/browser") -> dict:
    """cases: (spec file, title, error-or-None)."""
    suites: dict[str, dict] = {}
    for file, title, error in cases:
        suite = suites.setdefault(file, {"title": file, "file": file, "specs": [], "suites": []})
        result = {"status": "failed", "error": error} if error else {"status": "passed"}
        suite["specs"].append({
            "title": title, "file": file, "line": 10, "column": 1,
            "tests": [{"status": "unexpected" if error else "expected", "results": [result]}],
        })
    failed = sum(1 for _f, _t, e in cases if e)
    return {"config": {"rootDir": root}, "suites": list(suites.values()), "errors": [],
            "stats": {"expected": len(cases) - failed, "unexpected": failed, "flaky": 0, "skipped": 0}}


def junit_doc(cases: list[tuple[str, str, str, str | None]]) -> str:
    """cases: (file, classname, name, failure message or None)."""
    body = []
    for file, classname, name, message in cases:
        head = f'<testcase classname="{classname}" name="{name}" file="{file}" line="1" time="0.01"'
        if message is None:
            body.append(head + " />")
        else:
            body.append(f'{head}><failure message="{message}">traceback</failure></testcase>')
    return f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" tests="{len(cases)}">{"".join(body)}</testsuite></testsuites>'


def write_run(directory: Path, name: str, domain: str, cases) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if domain == "browser":
        (directory / f"{name}.json").write_text(json.dumps(pw_doc(cases)), encoding="utf-8")
    else:
        (directory / f"{name}.xml").write_text(junit_doc(cases), encoding="utf-8")


def layout(tmp_path: Path, domain: str, *, full, candidate_runs, anchor_runs, exit_code=1,
           anchor_infra: str | None = None, candidate_infra: str | None = None, missing_anchor=False,
           budget_exhausted: bool = False):
    """full/candidate_runs/anchor_runs are lists of case lists (one entry per run)."""
    candidate = tmp_path / "candidate"
    anchor = tmp_path / "anchor"
    write_run(candidate / "full", "results", domain, full)
    (candidate / "full" / "exit_code.txt").write_text(str(exit_code), encoding="utf-8")
    for index, cases in enumerate(candidate_runs):
        write_run(candidate / "isolated", f"case.{index}", domain, cases)
    if not missing_anchor:
        (anchor / "isolated").mkdir(parents=True, exist_ok=True)
        for index, cases in enumerate(anchor_runs):
            write_run(anchor / "isolated", f"case.{index}", domain, cases)
    if anchor_infra:
        (anchor / "isolated").mkdir(parents=True, exist_ok=True)
        (anchor / "isolated" / fc.INFRA_SENTINEL).write_text(anchor_infra, encoding="utf-8")
    if candidate_infra:
        (candidate / "isolated").mkdir(parents=True, exist_ok=True)
        (candidate / "isolated" / fc.INFRA_SENTINEL).write_text(candidate_infra, encoding="utf-8")
    if budget_exhausted:
        (candidate / "isolated").mkdir(parents=True, exist_ok=True)
        (candidate / "isolated" / fc.BUDGET_SENTINEL).write_text("exhausted", encoding="utf-8")
    return candidate, (None if missing_anchor else anchor)


def registry_file(tmp_path: Path, entries: list[dict]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8")
    return path


def entry(**overrides) -> dict:
    base = {
        "id": "example-flake", "domain": "browser", "case": f"a.spec.js{SEP}focus survives",
        "failure_signature": "placeholder", "first_confirmed_sha": "b" * 40,
        "tracking_reference": "docs/internal/QUALIFICATION_DETERMINISM.md#5", "expires": "2026-11-01",
        "classifier_runs": 8,
    }
    base.update(overrides)
    return base


def classify(tmp_path, domain, candidate, anchor, *, registry=None, anchor_sha=ANCHOR, candidate_sha=CANDIDATE):
    reg = registry if registry is not None else registry_file(tmp_path, [])
    state = fc.load_registry(reg, today=TODAY, version=(1, 0, 12))
    return fc.classify_cases(
        domain, candidate_sha, anchor_sha,
        fc.load_full_results(domain, candidate), fc.load_run_set(domain, candidate), fc.load_run_set(domain, anchor), state,
    )


CASE_FILE, CASE_TITLE = "a.spec.js", "focus survives"
BAD = pw_error("expect(locator).toBeFocused() failed\n\nExpected: focused\nReceived: inactive", "await expect(remove).toBeFocused();")
OTHER = pw_error("expect(locator).toBeVisible() failed\n\nExpected: visible\nReceived: hidden", "await expect(panel).toBeVisible();")
RUNS = fc.ISOLATED_RUNS_PER_REF


def failing(error=BAD, file=CASE_FILE, title=CASE_TITLE):
    return [(file, title, error)]


def passing(file=CASE_FILE, title=CASE_TITLE):
    return [(file, title, None)]


# --------------------------------------------------------------------------------------
# Structure: exactly one classifier, one registry, delegated semantics.
# --------------------------------------------------------------------------------------
def _walk_files(*suffixes: str):
    skip = {"node_modules", ".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache", "test-results", "playwright-report"}
    for path in ROOT.rglob("*"):
        if path.is_file() and path.suffix in suffixes and not (skip & set(path.relative_to(ROOT).parts)):
            yield path


def test_exactly_one_classifier_and_one_registry() -> None:
    classifiers = [p for p in _walk_files(".py") if "classif" in p.name and "failure" in p.name]
    assert classifiers == [CLASSIFIER_PATH]
    registries = [p for p in _walk_files(".json", ".yml", ".yaml", ".toml", ".txt")
                  if re.search(r"flake", p.name, re.I) and "node_modules" not in p.parts]
    assert registries == [REGISTRY_PATH]
    # No other module re-declares the classification vocabulary.
    definers = [p for p in _walk_files(".py") if "ANCHOR_REPRODUCED_FLAKE" in p.read_text(encoding="utf-8", errors="ignore")
                and p not in (CLASSIFIER_PATH, Path(__file__).resolve())]
    assert definers == []


def _workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _steps(path: Path) -> list[dict]:
    return list(next(iter(_workflow(path)["jobs"].values()))["steps"])


def _runs(path: Path) -> str:
    return "\n".join(step["run"] for step in _steps(path) if step.get("run"))


def test_both_workflows_delegate_to_the_one_classifier() -> None:
    for path, domain in ((TESTS_WORKFLOW, "pytest"), (BROWSER_WORKFLOW, "browser")):
        text = _runs(path)
        for subcommand in ("budget", "resolve-anchor", "metadata"):
            assert f"failure_classifier.py\" {subcommand}" in text or f"$classifier\" {subcommand}" in text, (path.name, subcommand)
        assert f'plan --domain {domain}' in text and f'classify --domain {domain}' in text, path.name
        assert ".github/qualification/known_flakes.json" in text
        assert text.count("failure_classifier.py") >= 1
    # Workflows own execution; semantics live only in the classifier.
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        raw = path.read_text(encoding="utf-8")
        for word in ("CANDIDATE_REGRESSION", "ANCHOR_REPRODUCED_FLAKE", "INCONCLUSIVE", "INFRASTRUCTURE_FAILURE"):
            assert word not in raw, f"{path.name} must not restate classification semantics ({word})"
        assert raw.count("KNOWN_FLAKE") == raw.count("::warning title=KNOWN_FLAKE::"), "KNOWN_FLAKE may only label the warning annotation"


def test_workflows_publish_identity_and_use_the_explicit_anchor_inputs() -> None:
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        workflow = _workflow(path)
        checkout = next(step for step in _steps(path) if step["name"] == "Checkout")
        assert checkout["with"]["fetch-depth"] == 0
        dispatch = (workflow.get("on") or workflow.get(True))["workflow_dispatch"]
        assert dispatch["inputs"]["anchor_sha"]["required"] is False
        resolve = next(step for step in _steps(path) if step["name"] == "Resolve qualification anchor and publish identity")
        assert resolve["env"]["QUALIFICATION_BEFORE"] == "${{ github.event.before }}"
        assert resolve["env"]["QUALIFICATION_PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
        assert resolve["env"]["QUALIFICATION_INPUT_ANCHOR"] == "${{ inputs.anchor_sha }}"
        for token in ("CANDIDATE_SHA", "QUALIFICATION_ANCHOR_SHA", "GITHUB_RUN_ID", "--summary-file", "--output-json"):
            assert token in resolve["run"], (path.name, token)
        uploads = [s for s in _steps(path) if str(s.get("uses", "")).startswith("actions/upload-artifact")]
        assert any("qualification-metadata" in s["with"]["name"] for s in uploads), path.name
        # Anchor derivation is delegated, never a shell fallback to main or a fixed SHA.
        assert "origin/main" not in resolve["run"] and "refs/heads/main" not in resolve["run"]


def test_playwright_retries_remain_zero_everywhere() -> None:
    config = (ROOT / "frontend" / "browser" / "playwright.config.js").read_text(encoding="utf-8")
    assert re.findall(r"\bretries\s*:\s*(\S+?)\s*,", config) == ["0"]
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW, ROOT / "frontend" / "browser" / "package.json"):
        assert "--retries" not in path.read_text(encoding="utf-8"), path.name
    for spec_file in (ROOT / "frontend" / "browser").glob("*.spec.js"):
        text = spec_file.read_text(encoding="utf-8")
        assert not re.search(r"\bretries\s*:", text), spec_file.name
        assert "test.describe.configure" not in text, spec_file.name


def test_no_pytest_rerun_plugin_or_rerun_flag() -> None:
    forbidden = ("pytest-rerunfailures", "rerunfailures", "pytest-retry", "pytest_retry", "flaky==", "pytest-flakefinder", "pytest-repeat")
    for manifest in (ROOT / "backend").glob("requirements*.*"):
        text = manifest.read_text(encoding="utf-8").lower()
        for name in forbidden:
            assert name not in text, f"{manifest.name} contains {name}"
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        raw = path.read_text(encoding="utf-8")
        for token in ("--reruns", "reruns-delay", "rerunfailures", "gh run rerun", "gh workflow run", "workflow_run:", "--retries"):
            assert token not in raw, f"{path.name} contains {token}"
        assert "continue-on-error" not in raw, path.name
    for name in ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"):
        assert not (ROOT / "backend" / name).exists()


def _loop_depths(script: str) -> list[tuple[int, str]]:
    """(loop depth, logical line) for every non-comment line of a shell script."""
    depth, result = 0, []
    for raw in script.replace("\\\n", " ").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        result.append((depth, line))
        depth += len(re.findall(r"^(?:for|while|until)\b", line)) - len(re.findall(r"^done\b", line))
    return result


def test_no_automatic_full_suite_rerun_loops() -> None:
    browser = [(d, l) for d, l in _loop_depths(_runs(BROWSER_WORKFLOW))]
    full_browser = [(d, l) for d, l in browser if re.search(r"\bnpm test\b", l)]
    assert len(full_browser) == 1 and full_browser[0][0] == 0, "the full Browser Runtime suite runs exactly once, outside any loop"
    for depth, line in browser:
        if "playwright test" in line and "--list" not in line:
            assert depth > 0 and " -g " in f" {line} ", f"only bounded, single-case isolated runs may invoke playwright: {line}"
    pytest_lines = [(d, l) for d, l in _loop_depths(_runs(TESTS_WORKFLOW)) if "pytest" in l and "-m pytest" in l]
    # A --collect-only invocation (the test inventory) collects and runs nothing.
    full = [(d, l) for d, l in pytest_lines if re.search(r"-m pytest tests/(\s|$)", l) and "--collect-only" not in l]
    assert len(full) == 1 and full[0][0] == 0, "the full pytest suite runs exactly once, outside any loop"
    for depth, line in pytest_lines:
        if line in [l for _d, l in full] or (depth == 0 and "--collect-only" in line):
            continue
        assert depth > 0 and '"$nodeid"' in line, f"unexpected pytest invocation: {line}"


def test_the_suite_runs_once_as_two_layers_and_milestone_manifests_are_never_executed() -> None:
    """docs/internal/QUALIFICATION_DETERMINISM.md section 11: one job definition, one full-suite
    invocation selecting one layer per matrix entry, each test in exactly one entry."""
    raw = TESTS_WORKFLOW.read_text(encoding="utf-8")
    assert "qualification.txt" not in raw and '"${cases[@]}"' not in raw and "mapfile" not in raw
    job = _workflow(TESTS_WORKFLOW)["jobs"]["test"]
    assert job["timeout-minutes"] == 25  # the 20-minute budget's severe-regression stop
    entries = job["strategy"]["matrix"]["include"]
    assert job["strategy"]["fail-fast"] is False
    contract = [entry for entry in entries if entry["layer"] == "contract"]
    runtime = [entry for entry in entries if entry["layer"] == "runtime"]
    assert {entry["select"] for entry in contract} == {"not real_runtime"}
    assert {entry["select"] for entry in runtime} == {"real_runtime"}
    for layer in (contract, runtime):
        shards = sorted(entry["shard"] for entry in layer)
        assert shards == [f"{index}/{len(layer)}" for index in range(1, len(layer) + 1)]
    assert sum(1 for entry in entries if entry["static"]) == 1
    assert job["env"]["PYTEST_LAYER"] == "${{ matrix.select }}"
    assert job["env"]["DP_TEST_SHARD"] == "${{ matrix.shard }}"
    # The inventory partitions over exactly the matrix's shard counts.
    assert (job["env"]["CONTRACT_SHARDS"], job["env"]["RUNTIME_SHARDS"]) == (len(contract), len(runtime))
    assert re.search(r'-m pytest tests/ -m "\$PYTEST_LAYER" .*--durations=', _runs(TESTS_WORKFLOW))


def test_a_hanging_layer_still_leaves_its_evidence() -> None:
    """QUAL-001 diagnostics: the full run's own step stops before the job does, so
    the always() upload of pytest.log still runs, and a test past 300 s dumps every
    thread's stack into that log first. Neither changes what runs or how it is judged."""
    job = _workflow(TESTS_WORKFLOW)["jobs"]["test"]
    step = next(s for s in _steps(TESTS_WORKFLOW) if s.get("id") == "full_pytest")
    assert step["timeout-minutes"] == 22 and step["timeout-minutes"] < job["timeout-minutes"]
    assert re.search(r'-m pytest tests/ -m "\$PYTEST_LAYER" --stall-dump=300 ', step["run"])
    # ...by a dump that holds the GIL: faulthandler_timeout walks running threads' frames without
    # it and can kill the run with SIGSEGV mid-dump (run 39349163860, exit 139).
    assert "faulthandler_timeout" not in step["run"]
    # Its own deadline ends pytest (stacks dumped on SIGABRT) before the step is cancelled.
    deadline = re.search(r"timeout --signal=ABRT --kill-after=(\d+) (\d+) python -m pytest tests/ ", step["run"])
    assert deadline and int(deadline[2]) + int(deadline[1]) < step["timeout-minutes"] * 60
    # ...and writes no core file: the dumped stacks in the log are the evidence.
    assert step["run"].index("ulimit -c 0") < step["run"].index("timeout --signal=ABRT")
    assert 'tee "$RUNNER_TEMP/pytest.log"' in step["run"]
    upload = next(s for s in _steps(TESTS_WORKFLOW) if str(s.get("uses", "")).startswith("actions/upload-artifact")
                  and "pytest-qualification" in s["with"]["name"])
    assert upload["if"] == "always()" and upload["with"]["path"] == "${{ runner.temp }}/pytest.log"


STALLED = """
import asyncio, threading, time

def busy_while(seconds):
    def busy(loop, until):
        while time.monotonic() < until:          # running Python, handing results to the loop
            loop.call_soon_threadsafe(lambda: None)

    async def main():
        worker = threading.Thread(target=busy, name="busy-worker",
                                  args=(asyncio.get_running_loop(), time.monotonic() + seconds))
        worker.start()
        await asyncio.to_thread(worker.join)

    asyncio.run(main())

def test_stalled():
    busy_while(1.0)

def test_stalled_and_failing():
    busy_while(1.0)
    assert False, "judged as before"
"""


def test_a_stalled_test_dumps_every_thread_and_task_and_goes_on(tmp_path) -> None:
    """--stall-dump writes every thread's stack and the loop's pending tasks
    once a test runs past it, holding the GIL, and each test keeps its own
    verdict -- where faulthandler_timeout crashed the run reading a busy thread."""
    (tmp_path / "conftest.py").write_text((Path(__file__).parent / "conftest.py").read_text())
    (tmp_path / "test_stalled.py").write_text(STALLED)
    # Its own run: the job's shard selection (and any added options) belong to the outer suite.
    env = {key: value for key, value in os.environ.items() if key not in ("DP_TEST_SHARD", "PYTEST_ADDOPTS")}
    run = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--stall-dump=0.3",
                          "test_stalled.py"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 1, run.stdout + run.stderr
    for test in ("test_stalled", "test_stalled_and_failing"):
        assert f"test_stalled.py::{test} still running after 0.3 s" in run.stderr
    assert run.stderr.count("(busy-worker)") == 2 and "(MainThread)" in run.stderr
    assert "1 failed, 1 passed" in run.stdout and "judged as before" in run.stdout


def _suite_conftest():
    import importlib.util
    spec = importlib.util.spec_from_file_location("stall_conftest", Path(__file__).parent / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_stall_dump_is_bounded_and_never_follows_an_abnormal_await_chain() -> None:
    """Collecting the dump can neither grow without limit nor loop: a cyclic
    or endless await chain is cut, as are the task list and the report."""
    import types
    stall = _suite_conftest()
    looped = types.SimpleNamespace(cr_frame=None)
    looped.cr_await = looped
    assert stall._await_chain(looped) == ["  (await chain revisits an awaitable; stopped)\n"]
    chain = None
    for _ in range(100_000):
        chain = types.SimpleNamespace(cr_frame=None, cr_await=chain)
    assert stall._await_chain(chain) == [f"  (await chain longer than {stall.STALL_AWAIT_LINKS}; cut)\n"]
    report = stall._bounded("x" * (stall.STALL_BYTES * 4))
    assert len(report.encode()) < stall.STALL_BYTES + 100
    assert report.endswith(f"(stall dump cut at {stall.STALL_BYTES} bytes)\n")
    assert stall._bounded("short") == "short"


def test_the_stall_dump_lists_a_bounded_number_of_tasks_with_their_await_chains() -> None:
    import asyncio
    import threading
    stall = _suite_conftest()
    stall.STALL_TASKS = 3
    ready, owned = threading.Event(), {}

    async def innermost_wait(event):
        await event.wait()

    async def main():
        owned["loop"], owned["done"] = asyncio.get_running_loop(), asyncio.Event()
        tasks = [asyncio.create_task(innermost_wait(owned["done"]), name=f"waiter-{i}") for i in range(10)]
        ready.set()
        await asyncio.gather(*tasks)

    thread = threading.Thread(target=asyncio.run, args=(main(),), name="loop-owner")
    thread.start()
    try:
        assert ready.wait(10)
        report = ""
        for _ in range(200):                   # the loop is found while its thread sits in _run_once
            report = stall._stall_report("node", 1)
            if "Task " in report:
                break
            threading.Event().wait(0.01)
        assert "(loop-owner)" in report
        # 11 tasks (10 waiters and main), shown in the loop's own set order: 3 listed, 8 counted.
        assert report.count("\nTask ") == 3 and "(8 more tasks not shown)" in report
        assert "innermost_wait" in report
        # One unreadable task costs only its own entry, never the stacks.
        def unreadable(awaitable):
            raise ValueError("abnormal awaitable")
        stall._await_chain = unreadable
        report = stall._stall_report("node", 1)
        assert "(task unreadable: ValueError('abnormal awaitable'))" in report and "(loop-owner)" in report
    finally:
        owned["loop"].call_soon_threadsafe(owned["done"].set)
        thread.join(10)
    assert not thread.is_alive()


def test_the_browser_suite_runs_once_split_by_spec_file_across_runners() -> None:
    job = _workflow(BROWSER_WORKFLOW)["jobs"]["browser-runtime"]
    assert job["timeout-minutes"] == 25 and job["strategy"]["fail-fast"] is False
    shards = job["strategy"]["matrix"]["shard"]
    assert shards == [f"{index}/{len(shards)}" for index in range(1, len(shards) + 1)]
    # One worker each (QUAL-002); eleven shards keep every shard's measured serial time under
    # fifteen minutes (725-873 s on Browser Runtime 50149545022; the conservative table, each
    # file's largest measured time, 10128 s across 194 spec files, plans about 921 s per shard;
    # each shard also spends about 1.5-2.5 minutes on setup before its suite). A failing shard's classification
    # is bound to the job's own deadline (test_the_classification_deadline_is_bound_to_the_job_limit)
    # and ends INCONCLUSIVE, with its evidence, when the suite leaves too little of it.
    assert len(shards) == 11
    assert job["env"]["PW_SHARD"] == "${{ matrix.shard }}"
    text = _runs(BROWSER_WORKFLOW)
    # The shard's whole spec files come from the one duration-weighted planner,
    # and exactly those are listed and run.
    assert 'shard_inventory.py" browser-plan --shard "$PW_SHARD" --dir .' in text
    assert '--list "${specs[@]}"' in text
    assert "--shard=" not in text
    # One worker per shard (QUAL-002): a shard's spec files never run concurrently
    # against its one backend, exactly as the classifier's isolated runs already do.
    assert 'npm test -- "${specs[@]}" --workers=1 ' in text
    inventory = _workflow(BROWSER_WORKFLOW)["jobs"]["inventory"]
    assert inventory["needs"] == "browser-runtime" and inventory["if"] == "${{ !cancelled() }}"
    assert int(inventory["env"]["BROWSER_SHARDS"]) == len(shards)
    # A spec file never splits across shards: one file shares one backend, as before.
    config = (ROOT / "frontend" / "browser" / "playwright.config.js").read_text(encoding="utf-8")
    assert re.search(r"fullyParallel\s*:\s*false", config)


def test_the_runtime_layer_runs_against_the_supported_rsync_and_nothing_skips() -> None:
    from executors.rsync.executor import MINIMUM_VERSION
    job = _workflow(TESTS_WORKFLOW)["jobs"]["test"]
    version = tuple(int(part) for part in job["env"]["RSYNC_VERSION"].split("."))
    assert version >= MINIMUM_VERSION  # the CI runtime meets the product minimum, never the reverse
    assert re.fullmatch(r"[0-9a-f]{64}", job["env"]["RSYNC_SHA256"])
    steps = {step["name"]: step for step in _steps(TESTS_WORKFLOW)}
    provide = steps["Provide the supported runtime (runtime layer)"]
    assert provide["if"] == "matrix.layer == 'runtime'"
    assert 'sha256sum -c -' in provide["run"] and "net.ipv4.ip_unprivileged_port_start=22" in provide["run"]
    assert "systemctl stop ssh.socket ssh.service" in provide["run"]
    asserted = steps["Assert the runtime layer prerequisites"]["run"]
    assert 'rsync --version | head -1 | grep -q "rsync  version $RSYNC_VERSION "' in asserted
    assert "(873, 22)" in asserted and "bind(" in asserted
    account = steps["Account for this layer"]
    assert account["if"] == "always()" and "sys.exit(1 if skipped else 0)" in account["run"]


def test_the_runtime_layer_runs_aria2_built_by_the_package_image_s_one_script() -> None:
    """The runtime layer exercises the aria2 DownloadPulse ships: the runner's own
    aria2 source rebuilt by the ONE build script the package image uses (the
    CONNECT exact-read patch, BitTorrent compiled out, +dp2), qualified by the
    same feature verifier before any test runs."""
    script = "packaging/aria2/build-package.sh"
    verifier = "packaging/aria2/verify-features.sh"
    assert (ROOT / script).is_file() and (ROOT / verifier).is_file()
    steps = {step["name"]: step for step in _steps(TESTS_WORKFLOW)}
    provide = steps["Provide the supported runtime (runtime layer)"]["run"]
    assert f'bash "$GITHUB_WORKSPACE/{script}"' in provide
    assert "ARIA2_PATCHED_VERSION" in provide
    # Never the archive's own binary: no bare aria2/libaria2-0 package argument.
    assert not re.search(r"apt-get install[^\n]*\s(aria2|libaria2-0)(\s|$)", provide, re.M)
    assert '"$RUNNER_TEMP"/aria2/packages/*.deb' in provide
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    # The patch set, the configuration and the version suffix live only in
    # packaging/aria2/: the workflow restates none of them.
    for owned in ("receiveResponse", "connect-tunnel-exact-read.patch", "--disable-bittorrent",
                  "dpkg-buildpackage", "debian/patches/series"):
        assert owned not in workflow
    asserted = steps["Assert the runtime layer prerequisites"]["run"]
    assert "*+dp2) ;;" in asserted
    assert f'bash "$GITHUB_WORKSPACE/{verifier}" "$ARIA2_PATCHED_VERSION"' in asserted


def test_the_layer_partition_runs_every_test_exactly_once() -> None:
    """The partition unit is the test node id (QUAL-001): each test of a module
    lands in exactly one shard, whatever the shard count, weighted by the
    committed timing table and never by what else was collected."""
    import conftest
    from conftest import parse_shard, shard_of
    nodes = sorted(f"{path.relative_to(ROOT / 'backend').as_posix()}::{name}"
                   for path in (ROOT / "backend" / "tests").glob("test_*.py")
                   for name in re.findall(r"^(?:async )?def (test_\w+)", path.read_text(encoding="utf-8"), re.M))
    assert len(nodes) > 1000
    table = json.loads(conftest.SHARD_TIMINGS.read_text(encoding="utf-8"))
    timed = sorted((set(table["contract"]) | set(table["runtime"])) - set(nodes))
    for layer in ("contract", "runtime"):
        for shards in (1, 2, 3, 5, 6, 8):
            owners = {node: [k for k in range(1, shards + 1) if shard_of(node, shards, layer) == k]
                      for node in nodes + timed}
            assert all(len(owner) == 1 for owner in owners.values())
    # A pure function: recomputed from nothing, every owner is the same.
    before = {node: shard_of(node, 8) for node in nodes + timed}
    conftest._shard_plan.cache_clear()
    assert before == {node: shard_of(node, 8) for node in nodes + timed}
    # The isolated scenario owns a shard of its own: nothing timed or hashed joins it.
    isolated = table["isolated"]
    assert isolated == ["tests/test_v113_identity_anchor.py::test_transfer_595_continues_after_debrid_link_with_every_member"]
    assert isolated[0] in table["contract"]
    assert [node for node in nodes + timed if shard_of(node, 8) == 1] == isolated
    # The weighted shards are balanced by the measured seconds (within the largest test).
    load = {}
    for node, seconds in table["contract"].items():
        load[shard_of(node, 8)] = load.get(shard_of(node, 8), 0.0) + seconds
    weighted = [load[k] for k in range(2, 9)]
    assert max(weighted) - min(weighted) <= max(seconds for node, seconds in table["contract"].items()
                                               if node not in isolated)
    # A heavy module is spread across shards, never held by one.
    heavy = [node for node in nodes if node.startswith("tests/test_v113_identity_anchor.py::")]
    assert len({shard_of(node, 8) for node in heavy}) > 1
    job = _workflow(TESTS_WORKFLOW)["jobs"]["test"]
    entries = job["strategy"]["matrix"]["include"]
    assert sum(1 for entry in entries if entry["layer"] == "contract") == 8
    assert sum(1 for entry in entries if entry["layer"] == "runtime") == 3
    # The static checks and the inventory ride the isolated shard.
    assert [entry["shard"] for entry in entries if entry["static"]] == ["1/8"]
    assert parse_shard("") is None and parse_shard("2/3") == (2, 3)
    for bad in ("0/3", "4/3"):
        with pytest.raises(pytest.UsageError):
            parse_shard(bad)


def test_every_workflow_loop_is_bounded_by_the_classifier_budget() -> None:
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        for _depth, line in _loop_depths(_runs(path)):
            if re.match(r"^(while|until)\b", line):
                assert re.match(r"^while IFS=\$'\\t' read -r [\w ]+; do$", line), f"unbounded loop in {path.name}: {line}"
            if re.match(r"^for\b", line) and "seq" in line:
                assert 'seq 1 "$ISOLATED_RUNS_PER_REF"' in line or "seq 1 90" in line or 'seq 1 "$count"' in line, f"{path.name}: {line}"
        text = _runs(path)
        if 'seq 1 "$count"' in text:
            # the run-count variable may only ever be one of the two budget values
            assert set(re.findall(r'count="([^"]+)"', text)) == {"$DISCRIMINATOR_RUNS_PER_REF", "$ISOLATED_RUNS_PER_REF"}
        raw = path.read_text(encoding="utf-8")
        # The budget has one owner: workflows never restate its values.
        assert "seq 1 8" not in raw and "seq 1 3" not in raw
        assert not re.search(r"\b(900\b|MAX_CASES_TO_CLASSIFY=|ISOLATED_RUNS_PER_REF=|DISCRIMINATOR_RUNS_PER_REF=)", raw)
        assert "seq 1 16" not in raw
        assert "MAX_CLASSIFICATION_WALL_TIME_SECONDS" in raw and "ISOLATED_RUNS_PER_REF" in raw


def test_first_failure_evidence_is_preserved_before_any_isolated_run() -> None:
    browser = _runs(BROWSER_WORKFLOW)
    assert browser.index('cp -a test-results "$full/test-results"') < browser.index("run_cases ")
    assert '--output="$pwout/$slug.$tag$i"' in browser, "isolated runs must not clean the original test-results"
    assert 'echo "$test_status" > "$full/exit_code.txt"' in browser
    assert "$full/results.json" in browser
    backend = _runs(TESTS_WORKFLOW)
    assert '--junitxml="$full/results.xml"' in backend and 'echo "$status" > "$full/exit_code.txt"' in backend
    for path, marker in ((BROWSER_WORKFLOW, "classification"), (TESTS_WORKFLOW, "classification")):
        uploads = [s for s in _steps(path) if str(s.get("uses", "")).startswith("actions/upload-artifact") and marker in s["with"]["name"]]
        assert uploads and uploads[0]["if"] == "always()"
        paths = uploads[0]["with"]["path"]
        assert "qualification/candidate" in paths and "qualification/anchor" in paths and "classification.json" in paths and "classification.md" in paths
    # The anchor is its own tree: own image, own dependency manifests, separate ports/venv.
    assert "docker build" in browser and "anchor_src/frontend/browser" in browser and "8082" in browser and "8083" in browser
    assert "anchor-venv" in backend and 'anchor_src/backend/requirements-dev.txt' in backend


# The classification window is bound to the job's own limit, the anchor always gets its share,
# and evidence survives a cancelled or killed job (Release and Publishing 4.4, 4.5 step 4).
def _job(path: Path) -> dict:
    return next(iter(_workflow(path)["jobs"].values()))


def _step(path: Path, step_id: str) -> dict:
    return next(step for step in _steps(path) if step.get("id") == step_id)


def test_the_classification_deadline_is_bound_to_the_job_limit() -> None:
    for path, step_id, domain in ((TESTS_WORKFLOW, "classify_pytest", "pytest"), (BROWSER_WORKFLOW, "classify_browser", "browser")):
        job, raw = _job(path), path.read_text(encoding="utf-8")
        # One value: the job's limit and the classifier's view of it are the same YAML node.
        assert "timeout-minutes: &job-timeout-minutes " in raw and "JOB_TIMEOUT_MINUTES: *job-timeout-minutes" in raw
        assert job["env"]["JOB_TIMEOUT_MINUTES"] == job["timeout-minutes"]
        first = _steps(path)[0]["run"]
        assert 'echo "JOB_STARTED_EPOCH=$(date +%s)" >> "$GITHUB_ENV"' in first, path.name
        resolve = next(s for s in _steps(path) if s["name"] == "Resolve qualification anchor and publish identity")["run"]
        assert re.search(r'budget --job-started-epoch "\$JOB_STARTED_EPOCH" \\\s+--job-timeout-minutes "\$JOB_TIMEOUT_MINUTES" >> "\$GITHUB_ENV"', resolve)
        run = _step(path, step_id)["run"]
        # deadline = min(step start + MAX_CLASSIFICATION_WALL_TIME_SECONDS, JOB_DEADLINE_EPOCH), before any planning.
        start = run.index("deadline=$(( $(date +%s) + MAX_CLASSIFICATION_WALL_TIME_SECONDS ))")
        bound = run.index('if [ "$deadline" -gt "$JOB_DEADLINE_EPOCH" ]; then deadline="$JOB_DEADLINE_EPOCH"; fi')
        assert start < bound < run.index(f"plan --domain {domain}")
        assert f'plan --domain {domain} --candidate-results "$cand" --deadline-epoch "$deadline"' in run
        assert f'discriminate --domain {domain} --deadline-epoch "$deadline"' in run
        # No isolated run is bounded by the whole remaining window: each by its case's own limit
        # from the plan, capped by its ref's deadline; the candidate's first stage by its share.
        assert 'timeout "$remaining"' not in run and 'remaining=$(( deadline - ' not in run
        assert run.count('remaining=$(( ref_deadline - $(date +%s) ))') == 1
        assert 'if [ "$run_timeout" -gt "$remaining" ]; then run_timeout="$remaining"; fi' in run
        assert "jq -r .projection.candidate_deadline_epoch" in run and '"$cand_deadline"' in run
    # The suite's own step cap plus the evidence reserve fits inside the job, and the hung suite's
    # own deadline ends it before that cap.
    job, full = _job(TESTS_WORKFLOW), _step(TESTS_WORKFLOW, "full_pytest")
    assert full["timeout-minutes"] * 60 + fc.EVIDENCE_RESERVE_SECONDS < job["timeout-minutes"] * 60
    assert fc.job_deadline_epoch(0, job["timeout-minutes"]) == job["timeout-minutes"] * 60 - fc.EVIDENCE_RESERVE_SECONDS


def test_evidence_survives_cancellation_and_is_captured_before_containers_are_removed() -> None:
    for path, step_id, domain in ((TESTS_WORKFLOW, "classify_pytest", "pytest"), (BROWSER_WORKFLOW, "classify_browser", "browser")):
        run = _step(path, step_id)["run"]
        # The interim record (state interrupted) exists before planning and is rewritten per phase.
        assert run.index("progress planning") < run.index(f"plan --domain {domain}") < run.index('progress "classify"')
        assert run.index('progress "classify"') < run.index(f"classify --domain {domain}")
        assert f'--output-json "$q/{domain}-classification.json"' in run.split("progress planning")[0]
    steps = _steps(BROWSER_WORKFLOW)
    names = [step["name"] for step in steps]
    capture = names.index("Capture container state and logs on failure or cancellation")
    assert steps[capture]["if"] == "failure() || cancelled()"
    assert "capture_runtime" in steps[capture]["run"] and "containers-final" in steps[capture]["run"]
    uploads = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/upload-artifact")
               and "classification" in step["with"]["name"]]
    assert uploads and capture < min(uploads) and "qualification/containers-final" in steps[uploads[0]]["with"]["path"]
    assert all(step.get("if") in ("always()", "failure() || cancelled()") for step in steps[capture:])
    runtime = next(s for s in steps if s["name"] == "Start open and password-authenticated candidates")["run"]
    for field in ("RestartCount", "json .State", "docker logs --timestamps"):
        assert field in runtime.split("capture_runtime()")[1], field
    run = _step(BROWSER_WORKFLOW, "classify_browser")["run"]
    # The full run's containers are captured before the fresh pair replaces them ...
    assert run.index('capture_runtime "$cand/containers-full" dp-browser-open dp-browser-auth dp-browser-contract') \
        < run.index("docker rm -f dp-browser-open dp-browser-auth")
    # ... and the anchor's as soon as its first-stage runs end, before any later stage.
    assert run.index('capture_runtime "$anch/containers" dp-anchor-open dp-anchor-auth') < run.index('progress "discriminator decision"')
    assert run.index('capture_runtime "$anch/containers"') < run.index("docker rm -f dp-anchor-open dp-anchor-auth")


def _timed_browser_case(directory: Path, seconds: float) -> Path:
    """A failed full run whose failing case measured ``seconds`` (Playwright result duration)."""
    document = pw_doc(failing() + [(CASE_FILE, "other", None)])
    document["suites"][0]["specs"][0]["tests"][0]["results"][0]["duration"] = int(seconds * 1000)
    candidate = directory / "candidate"
    (candidate / "full").mkdir(parents=True)
    (candidate / "full" / "results.json").write_text(json.dumps(document), encoding="utf-8")
    (candidate / "full" / "exit_code.txt").write_text("1", encoding="utf-8")
    (directory / "anchor" / "isolated").mkdir(parents=True)
    return candidate


def _plan(candidate: Path, deadline_epoch: int) -> tuple[int, dict, str]:
    out_json, out_tsv = candidate.parent / "plan.json", candidate.parent / "plan.tsv"
    code = fc.main(["plan", "--domain", "browser", "--candidate-results", str(candidate), "--deadline-epoch", str(deadline_epoch),
                    "--output-json", str(out_json), "--output-tsv", str(out_tsv)])
    return code, json.loads(out_json.read_text()), out_tsv.read_text()


def test_a_first_stage_projected_past_the_deadline_is_inconclusive_at_once(tmp_path) -> None:
    import time

    started = time.monotonic()
    # 45 s per run x 8 runs x 2 refs alone is 720 s; 300 s remain before the job deadline.
    candidate = _timed_browser_case(tmp_path / "over", 45)
    code, plan, tsv = _plan(candidate, int(time.time()) + 300)
    assert code == fc.PLAN_OVER_BUDGET and tsv == "" and plan["projection"]["fits"] is False
    assert plan["projection"]["projected_seconds"] > plan["projection"]["available_seconds"]
    result = classify(tmp_path / "over", "browser", candidate, tmp_path / "over" / "anchor")
    assert result["classification"] == "INCONCLUSIVE" and result["exit_code"] == 22
    assert "projected" in result["reason"] and "exceeds the available" in result["reason"] and "before the job deadline" in result["reason"]
    assert result["anchor_runs"] == 0 and result["candidate_runs"] == 0
    assert time.monotonic() - started < 5
    # The same case with enough time is planned, its runs bounded by its own measured duration and
    # never past its ref's share; the candidate's share ends before the deadline, leaving the anchor its own.
    candidate = _timed_browser_case(tmp_path / "fits", 45)
    deadline = int(time.time()) + 3000
    code, plan, tsv = _plan(candidate, deadline)
    projection = plan["projection"]
    assert code == fc.PLAN_WITHIN_BUDGET and projection["fits"] is True
    run_timeout = int(tsv.rstrip("\n").split("\t")[3])
    assert run_timeout == fc.run_timeout_seconds("browser", 45, projection["ref_share_seconds"]) <= projection["ref_share_seconds"]
    assert run_timeout < projection["ref_share_seconds"]  # bounded by the case, not by the window
    anchor_window = deadline - projection["candidate_deadline_epoch"]
    assert anchor_window >= projection["ref_share_seconds"] + fc.SETUP_ALLOWANCE_SECONDS["browser"]["anchor"]
    # A hung case can never take more than its ref's share.
    assert fc.run_timeout_seconds("pytest", 10_000, 120) == 120


def _anchor_needed(candidate: Path, anchor: Path) -> int:
    return fc.main(["anchor-needed", "--domain", "browser", "--candidate-results", str(candidate),
                    "--anchor-results", str(anchor)])


def test_the_anchor_stage_is_skipped_only_when_it_cannot_change_the_verdict(tmp_path) -> None:
    # The candidate did not reproduce its failure in any of its bounded runs: INCONCLUSIVE whatever
    # the anchor shows, so no anchor work is started, and the classification says so.
    candidate, anchor = layout(tmp_path / "quiet", "browser", full=failing(),
                               candidate_runs=[passing()] * RUNS, anchor_runs=[])
    assert _anchor_needed(candidate, anchor) == fc.ANCHOR_NOT_NEEDED == 15
    note = (anchor / "isolated" / fc.ANCHOR_NOT_RUN_NOTE).read_text(encoding="utf-8")
    assert "no failing case reproduced" in note
    result = classify(tmp_path / "quiet", "browser", candidate, anchor)
    assert result["classification"] == "INCONCLUSIVE" and "did not reproduce" in result["reason"]
    assert result["anchor_runs"] == 0 and result["anchor_not_run"] == note.strip()
    assert "Anchor stage not run:" in fc.render_summary(result)
    # The same with a different failure in the candidate's runs: still INCONCLUSIVE whatever the anchor shows.
    candidate, anchor = layout(tmp_path / "other", "browser", full=failing(),
                               candidate_runs=[failing(OTHER)] * RUNS, anchor_runs=[])
    assert _anchor_needed(candidate, anchor) == 15

    # Everything else keeps the anchor stage, and writes no note.
    cases = {
        "reproduced once": dict(candidate_runs=[failing()] + [passing()] * (RUNS - 1)),
        "budget ran out": dict(candidate_runs=[passing()] * 3, budget_exhausted=True),
        "candidate infrastructure": dict(candidate_runs=[passing()] * RUNS, candidate_infra="pair did not start"),
        "no candidate run": dict(candidate_runs=[]),
        "a case never ran": dict(candidate_runs=[passing(title="another case")] * RUNS),
    }
    for name, kwargs in cases.items():
        root = tmp_path / name.replace(" ", "-")
        candidate, anchor = layout(root, "browser", full=failing(), anchor_runs=[], **kwargs)
        assert _anchor_needed(candidate, anchor) == 0, name
        assert not (anchor / "isolated" / fc.ANCHOR_NOT_RUN_NOTE).exists(), name
    # More failing cases than the budget classifies: nothing to decide here, the anchor path is unchanged.
    many = [(CASE_FILE, f"case {n}", BAD) for n in range(fc.MAX_CASES_TO_CLASSIFY + 1)]
    candidate, anchor = layout(tmp_path / "many", "browser", full=many, candidate_runs=[], anchor_runs=[])
    assert _anchor_needed(candidate, anchor) == 0


def test_a_skipped_anchor_can_never_support_a_verdict_the_anchor_was_needed_for(tmp_path) -> None:
    # Fail closed: if the anchor's runs are missing while the candidate reproduced the failure
    # (whatever the note says), the case is INCONCLUSIVE and blocking, never a regression or a pass.
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * RUNS, anchor_runs=[])
    (anchor / "isolated" / fc.ANCHOR_NOT_RUN_NOTE).write_text("forged\n", encoding="utf-8")
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "INCONCLUSIVE" and result["exit_code"] == 22
    assert "no anchor isolated runs" in result["reason"]


def test_the_browser_workflow_asks_the_classifier_before_any_anchor_work() -> None:
    text = _runs(BROWSER_WORKFLOW)
    decision = text.index('python "$classifier" anchor-needed --domain browser --candidate-results "$cand" --anchor-results "$anch"')
    assert text.index('capture_runtime "$cand/containers-isolated" dp-browser-open dp-browser-auth') < decision
    guard = text.index('if [ "$?" -ne 15 ]; then', decision)
    assert guard < text.index('progress "anchor setup"') < text.index('docker build', guard)
    # Only exit 15 skips: any other answer, an error included, keeps the anchor stage.
    assert text.count("anchor-needed") == 1 and text.count('-ne 15 ]') == 1
    assert "anchor-needed" not in _runs(TESTS_WORKFLOW)


def test_a_measured_classification_that_fitted_is_still_planned(tmp_path) -> None:
    import time

    # The projection refuses only what cannot fit. The shapes below are the ISOLATED-run
    # durations measured on 1.0.14 candidate de976087 (Browser Runtime 48248705355 shard 3: one
    # 2.2 s case, about 540 s left before the job deadline, classified in 109 s; shard 11: one
    # 17.5 s case, about 480 s left, classified in 327 s): with those durations project_stage
    # plans them. The classifier's own plan projects from the FULL-run durations instead
    # (``_plan`` below reads the case's full-run time), and there the outcome differs: s11's
    # full-run 24.4 s is refused at about 483 s left, and rt 3/3's full-run hang is refused.
    for name, seconds, available in (("s3", 2.2, 540), ("s11", 17.5, 480)):
        projection = fc.project_stage("browser", [seconds], available, runs_per_ref=fc.ISOLATED_RUNS_PER_REF,
                                      include_setup=True)
        assert projection["fits"] is True, (name, projection)
    candidate = _timed_browser_case(tmp_path / "s3", 2.2)
    code, plan, tsv = _plan(candidate, int(time.time()) + 540)
    assert code == fc.PLAN_WITHIN_BUDGET and plan["projection"]["fits"] is True and tsv
    # The Tests runtime shape as an isolated run (a 10 s case passing in isolation) fits the
    # window measured on the killed rt 3/3 shard (847 s left). This is a statement about
    # project_stage with that isolated duration only: the plan projects from the full-run
    # duration, where rt 3/3's ~189 s hang is refused.
    assert fc.project_stage("pytest", [10.0], 847, runs_per_ref=fc.ISOLATED_RUNS_PER_REF, include_setup=True)["fits"]


def test_an_interrupted_classifier_leaves_an_unresolved_record_never_a_pass(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 2, anchor_runs=[])
    out_json, out_md = tmp_path / "c.json", tmp_path / "c.md"
    assert fc.main(["record", "--domain", "browser", "--phase", "anchor setup", "--candidate-sha", CANDIDATE,
                    "--anchor-sha", ANCHOR, "--candidate-results", str(candidate), "--anchor-results", str(anchor),
                    "--output-json", str(out_json), "--output-summary", str(out_md)]) == 0
    record = json.loads(out_json.read_text())
    assert record["state"] == "interrupted" and record["phase"] == "anchor setup"
    assert record["classification"] == "INCONCLUSIVE" and record["exit_code"] not in (0, 10)
    assert record["candidate_runs"] == 2 and record["anchor_runs"] == 0 and "never a pass" in record["reason"]
    assert "interrupted" in out_md.read_text()
    done, document, _summary = _classify_cli(tmp_path, candidate, anchor, registry_file(tmp_path, []))
    assert document["state"] == "complete"


# --------------------------------------------------------------------------------------
# Classifier structure: bounded budget, exact vocabulary, no network, git-only subprocess.
# --------------------------------------------------------------------------------------
def _module_constants() -> dict:
    tree = ast.parse(CLASSIFIER_PATH.read_text(encoding="utf-8"))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return values


def test_classifier_budget_is_bounded_and_single_owner() -> None:
    constants = _module_constants()
    assert constants["MAX_CASES_TO_CLASSIFY"] == 3 == fc.MAX_CASES_TO_CLASSIFY
    assert constants["ISOLATED_RUNS_PER_REF"] == 8 == fc.ISOLATED_RUNS_PER_REF
    assert constants["FULL_SUITE_AUTOMATIC_RERUNS"] == 0 == fc.FULL_SUITE_AUTOMATIC_RERUNS
    assert constants["DISCRIMINATOR_RUNS_PER_REF"] == 16 == fc.DISCRIMINATOR_RUNS_PER_REF
    assert 0 < fc.SPECIFICITY_ALPHA <= 0.05 and constants["SPECIFICITY_ALPHA"] == fc.SPECIFICITY_ALPHA
    assert 0 < fc.MAX_CLASSIFICATION_WALL_TIME_SECONDS <= 15 * 60
    assert 0 < fc.MAX_REGISTRY_ENTRIES <= 10 and 0 < fc.MAX_REGISTRY_EXPIRY_DAYS <= 180
    assert 0 < fc.EVIDENCE_RESERVE_SECONDS < fc.MAX_CLASSIFICATION_WALL_TIME_SECONDS
    printed = subprocess.run([sys.executable, str(CLASSIFIER_PATH), "budget"], capture_output=True, text=True, check=True).stdout
    expected = {
        "MAX_CASES_TO_CLASSIFY": "3", "ISOLATED_RUNS_PER_REF": "8", "DISCRIMINATOR_RUNS_PER_REF": "16",
        "MAX_CLASSIFICATION_WALL_TIME_SECONDS": str(fc.MAX_CLASSIFICATION_WALL_TIME_SECONDS), "FULL_SUITE_AUTOMATIC_RERUNS": "0",
        "EVIDENCE_RESERVE_SECONDS": str(fc.EVIDENCE_RESERVE_SECONDS),
    }
    assert dict(line.split("=") for line in printed.split()) == expected
    # Given the job's start and limit, the same budget also names the job's classification deadline.
    bound = subprocess.run([sys.executable, str(CLASSIFIER_PATH), "budget", "--job-started-epoch", "1000",
                            "--job-timeout-minutes", "25"], capture_output=True, text=True, check=True).stdout
    assert dict(line.split("=") for line in bound.split()) == {
        **expected, "JOB_DEADLINE_EPOCH": str(1000 + 25 * 60 - fc.EVIDENCE_RESERVE_SECONDS)}


def test_classification_set_and_exit_codes_are_exact() -> None:
    assert fc.CLASSIFICATIONS == ("PASS", "CANDIDATE_REGRESSION", "ANCHOR_REPRODUCED_FLAKE", "KNOWN_FLAKE", "INCONCLUSIVE", "INFRASTRUCTURE_FAILURE")
    assert set(fc.EXIT_CODES) == set(fc.CLASSIFICATIONS) and len(set(fc.EXIT_CODES.values())) == 6
    assert fc.NON_BLOCKING == {"PASS", "KNOWN_FLAKE"}
    assert fc.EXIT_CODES["PASS"] == 0 and fc.EXIT_CODES["KNOWN_FLAKE"] == 10
    assert all(code >= 20 for name, code in fc.EXIT_CODES.items() if name not in fc.NON_BLOCKING)
    doc = DOC.read_text(encoding="utf-8")
    for name in fc.CLASSIFICATIONS:
        assert f"`{name}`" in doc


def test_classifier_uses_only_stdlib_never_the_network_and_only_git_subprocesses() -> None:
    tree = ast.parse(CLASSIFIER_PATH.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names)
    assert not imported & {"urllib", "http", "socket", "ssl", "ftplib", "smtplib", "xmlrpc", "requests", "httpx", "aiohttp"}
    source = CLASSIFIER_PATH.read_text(encoding="utf-8")
    assert "api.github.com" not in source and "GITHUB_TOKEN" not in source
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in {"run", "Popen", "call", "check_output"} and getattr(n.func.value, "id", "") == "subprocess"]
    assert len(calls) == 1
    argv = calls[0].args[0]
    assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Constant) and argv.elts[0].value == "git"


PRODUCT_PATHS = (
    "backend/api/", "backend/application/", "backend/auth/", "backend/core/", "backend/db/", "backend/executors/",
    "backend/integrations/", "backend/postprocessors/", "backend/providers/", "backend/services/", "backend/transfers/",
    "frontend/static/", "Dockerfile", "entrypoint.sh",
)
QUALIFICATION_OWNED = (
    ".github/workflows/browser-runtime.yml", ".github/workflows/tests.yml",
    ".github/qualification/failure_classifier.py", ".github/qualification/known_flakes.json",
    ".github/qualification/shard_inventory.py", ".github/qualification/pytest_seconds.json",
    ".github/qualification/browser_spec_seconds.json",
    "docs/internal/QUALIFICATION_DETERMINISM.md", "backend/tests/test_qualification_infrastructure_contract.py",
    "backend/tests/test_universal_lifecycle.py",
    "frontend/browser/ui-regression-restoration.spec.js", "frontend/browser/ui-fix-ws1-p2.spec.js",
    "frontend/browser/ui-fix-ws2-p1.spec.js", "frontend/browser/settings-directory-browser.spec.js",
    "frontend/browser/group-candidates.spec.js", "frontend/browser/ui-presentation-owners.spec.js", "CLAUDE.md",
)


def test_qualification_infrastructure_lives_outside_product_source() -> None:
    for owned in QUALIFICATION_OWNED:
        assert (ROOT / owned).is_file(), owned
        assert not any(owned == product or owned.startswith(product) for product in PRODUCT_PATHS), owned
    # Product code never imports or reads the qualification infrastructure.
    for base in ("api", "application", "auth", "core", "db", "executors", "integrations", "postprocessors", "providers", "services", "transfers"):
        for path in (ROOT / "backend" / base).rglob("*.py"):
            assert "failure_classifier" not in path.read_text(encoding="utf-8"), path
    assert "known_flakes" not in (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "failure_classifier" not in dockerfile and "known_flakes" not in dockerfile and ".github" not in dockerfile


def test_documentation_and_claude_md_point_to_the_policy() -> None:
    doc = DOC.read_text(encoding="utf-8")
    for heading in ("anchor", "classification", "budget", "registry", "first-failure", "adversarial", "Gate 9"):
        assert heading.lower() in doc.lower()
    assert "Do not repeatedly rerun full qualification to chase green." in doc
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "docs/internal/QUALIFICATION_DETERMINISM.md" in claude
    assert "Do not repeatedly rerun full qualification to chase green." in claude
    assert "Use candidate-vs-anchor classification." in claude
    # The product defect behind the WS2-P1 focus test was carried, deliberately unfixed, until the canonical
    # modal owner corrected it at its lifecycle boundary; the record now says exactly that and no more.
    section = doc.split("## 10. Findings carried by this workstream")[1].split("## 11.")[0]
    flat = " ".join(section.split())
    assert "ui-settings-modal.js" in flat and "resolved" in flat.lower()
    assert "not fixed and not masked" not in flat
    assert "parked on `<body>`" in flat
    assert "intermittently flaky" not in claude, "the mirror failover test is deterministic now"
    assert "test_mirrors_share_one_artifact_and_failover_retires_partial_bytes" not in claude.split("## 10.")[1]


# Standing adversarial lifecycle/concurrency preflight policy.
PREFLIGHT_FIELDS = (
    "Invariant", "Canonical owner", "Acquisition transition", "Release/finalization transition",
    "Cancellation behavior", "Crash behavior", "Restart behavior", "Timeout/lease behavior",
    "Stale-owner behavior", "Concurrent-owner behavior", "Batch/serial timing behavior", "Fail-closed behavior",
)
PREFLIGHT_CHALLENGES = (
    "live owner cannot be stolen", "dead owner cannot block forever", "stale owner cannot finalize",
    "long operation crosses nominal lease/timeout", "later batch item gets fresh timing",
    "cancellation at await boundaries", "callee swallows cancellation", "restart during ownership",
    "two workers race acquisition", "missing required lifecycle state fails closed",
)
PREFLIGHT_TRIGGERS = (
    "Ownership, leases, claims, locks, retry, recovery, cleanup, reconciliation, scheduler state,",
    "resource binding, selection / input-required, failover, concurrency and restart/crash",
)


def test_lifecycle_concurrency_preflight_is_a_standing_policy() -> None:
    doc = DOC.read_text(encoding="utf-8")
    section = doc.split("## 8. Lifecycle / concurrency adversarial preflight")[1].split("## 9.")[0]
    for text in PREFLIGHT_FIELDS + PREFLIGHT_CHALLENGES + PREFLIGHT_TRIGGERS:
        assert text in section, text
    assert "Gate 9 must not be the first place these cases are considered." in section
    assert "before production edits" in section


# --------------------------------------------------------------------------------------
# Registry validation.
# --------------------------------------------------------------------------------------
def test_committed_registry_validates_and_has_no_active_entries() -> None:
    state = fc.load_registry(REGISTRY_PATH, today=datetime.datetime.now(datetime.timezone.utc).date(), version=fc.parse_version((ROOT / "VERSION").read_text()))
    assert state.fatal == "" and state.rejected == []
    assert len(state.active) <= fc.MAX_REGISTRY_ENTRIES
    # The four known flakes were fixed, not registered. Adding an entry is a Gate 9 change and
    # must update this expectation deliberately.
    assert state.active == []
    assert subprocess.run([sys.executable, str(CLASSIFIER_PATH), "validate-registry", "--registry", str(REGISTRY_PATH)], capture_output=True).returncode == 0


@pytest.mark.parametrize("mutation,expected", [
    ({"case": f"*.spec.js{SEP}anything"}, "wildcard"),
    ({"case": f"a.spec.js{SEP}t?"}, "wildcard"),
    ({"case": "a.spec.js"}, "whole-file"),
    ({"domain": "pytest", "case": "tests/test_x.py"}, "whole-file"),
    ({"domain": "pytest", "case": "tests/test_x.py::"}, "whole-file"),
    ({"domain": "other"}, "domain"),
    ({"expires": ""}, "expires"),
    ({"expires": "someday"}, "expires"),
    ({"expires": "2026-09-18"}, "expired"),
    ({"expires": "2030-01-01"}, "days away"),
    ({"expires": "release:1.0.12"}, "release boundary"),
    ({"first_confirmed_sha": "abc"}, "first_confirmed_sha"),
    ({"tracking_reference": " "}, "tracking_reference"),
    ({"classifier_runs": 0}, "classifier_runs"),
    ({"classifier_runs": 8.5}, "classifier_runs"),
    ({"id": "X"}, "id"),
    ({"failure_signature": ""}, "failure_signature"),
])
def test_malformed_or_expired_registry_entries_are_rejected(tmp_path, mutation, expected) -> None:
    state = fc.load_registry(registry_file(tmp_path, [entry(**mutation)]), today=TODAY, version=(1, 0, 12))
    assert state.active == [] and len(state.rejected) == 1
    assert expected in state.rejected[0]["reason"]


def test_registry_shape_limits_and_release_boundary(tmp_path) -> None:
    unknown = entry()
    unknown["skip"] = True
    assert "unknown keys" in fc.load_registry(registry_file(tmp_path, [unknown]), today=TODAY, version=None).rejected[0]["reason"]
    missing = entry()
    del missing["expires"]
    assert "missing keys" in fc.load_registry(registry_file(tmp_path, [missing]), today=TODAY, version=None).rejected[0]["reason"]
    many = [entry(id=f"flake-{n:02d}", case=f"a.spec.js{SEP}t{n}") for n in range(fc.MAX_REGISTRY_ENTRIES + 1)]
    assert "exceeds" in fc.load_registry(registry_file(tmp_path, many), today=TODAY, version=None).fatal
    duplicate = fc.load_registry(registry_file(tmp_path, [entry(), entry(id="another-id")]), today=TODAY, version=None)
    assert len(duplicate.active) == 1 and "duplicate case" in duplicate.rejected[0]["reason"]
    assert fc.load_registry(tmp_path / "missing.json", today=TODAY, version=None).fatal
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert fc.load_registry(bad, today=TODAY, version=None).fatal
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema_version": 2, "entries": []}), encoding="utf-8")
    assert fc.load_registry(wrong, today=TODAY, version=None).fatal
    ok_release = fc.load_registry(registry_file(tmp_path, [entry(expires="release:1.0.13")]), today=TODAY, version=(1, 0, 12))
    assert len(ok_release.active) == 1
    unknown_version = fc.load_registry(registry_file(tmp_path, [entry(expires="release:1.0.13")]), today=TODAY, version=None)
    assert unknown_version.active == [] and "unavailable" in unknown_version.rejected[0]["reason"]
    assert len(fc.load_registry(registry_file(tmp_path, [entry(expires=TODAY.isoformat())]), today=TODAY, version=None).active) == 1


# --------------------------------------------------------------------------------------
# Anchor derivation (explicit, git-only, fail closed, never main).
# --------------------------------------------------------------------------------------
def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    shas = {}
    for name in ("root", "one", "two"):
        (path / f"{name}.txt").write_text(name, encoding="utf-8")
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", name)
        shas[name] = _git(path, "rev-parse", "HEAD")
    _git(path, "checkout", "-q", "-b", "1.0.12")
    (path / "branch.txt").write_text("b", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "branch tip")
    shas["tip"] = _git(path, "rev-parse", "HEAD")
    shas["repo"] = path
    return shas


def test_anchor_rules_per_event(repo) -> None:
    path, tip = repo["repo"], repo["tip"]
    assert fc.resolve_anchor("push", tip, before=repo["two"], repo=path) == (repo["two"], "push: github.event.before")
    assert fc.resolve_anchor("pull_request", tip, pr_base_sha=repo["one"], repo=path)[0] == repo["one"]
    assert fc.resolve_anchor("workflow_dispatch", tip, input_anchor=repo["root"], repo=path)[0] == repo["root"]
    assert fc.resolve_anchor("workflow_dispatch", tip, repo=path) == (repo["two"], "workflow_dispatch: candidate first parent")


def test_anchor_fails_closed_and_never_falls_back_to_main(repo) -> None:
    path, tip = repo["repo"], repo["tip"]
    main_tip = _git(path, "rev-parse", "main")
    cases = [
        fc.resolve_anchor("push", tip, before=fc.ZERO_SHA, repo=path),
        fc.resolve_anchor("push", tip, before="", repo=path),
        fc.resolve_anchor("push", tip, before="d" * 40, repo=path),
        fc.resolve_anchor("push", tip, before="not-a-sha", repo=path),
        fc.resolve_anchor("pull_request", tip, pr_base_sha="", repo=path),
        fc.resolve_anchor("pull_request", tip, pr_base_sha="e" * 40, repo=path),
        fc.resolve_anchor("workflow_dispatch", tip, input_anchor="f" * 40, repo=path),
        fc.resolve_anchor("workflow_dispatch", repo["root"], repo=path),  # root commit has no first parent
        fc.resolve_anchor("push", tip, before=tip, repo=path),  # anchor equal to candidate
        fc.resolve_anchor("schedule", tip, before=repo["two"], repo=path),
        fc.resolve_anchor("push", "short", before=repo["two"], repo=path),
    ]
    for anchor, reason in cases:
        assert anchor == fc.UNRESOLVED_ANCHOR and reason, (anchor, reason)
        assert anchor != main_tip
    # A tag/new-branch push does not silently borrow main's tip or any parent.
    assert fc.resolve_anchor("push", tip, before=fc.ZERO_SHA, repo=path)[0] != main_tip


def test_resolve_anchor_cli_exit_codes(repo) -> None:
    base = [sys.executable, str(CLASSIFIER_PATH), "resolve-anchor", "--repo", str(repo["repo"]), "--candidate-sha", repo["tip"]]
    ok = subprocess.run([*base, "--event", "push", "--before", repo["two"]], capture_output=True, text=True)
    assert ok.returncode == 0 and f"QUALIFICATION_ANCHOR_SHA={repo['two']}" in ok.stdout
    bad = subprocess.run([*base, "--event", "push", "--before", fc.ZERO_SHA], capture_output=True, text=True)
    assert bad.returncode == fc.ANCHOR_UNRESOLVED and "QUALIFICATION_ANCHOR_SHA=UNRESOLVED" in bad.stdout and "QUALIFICATION_ANCHOR_REASON=" in bad.stdout


# --------------------------------------------------------------------------------------
# Normalization: volatile noise only.
# --------------------------------------------------------------------------------------
def test_normalization_removes_only_volatile_noise() -> None:
    a = ("Error: expect(locator).toBeChecked() failed at /home/runner/work/downloadpulse/downloadpulse/frontend/browser/x.spec.js:272:3 "
         "http://127.0.0.1:8081/api/settings 2026-09-19T05:44:15.5805Z run_id: 35413335456 "
         "id 20670d5cec91443e84b9af12e1505182 sha " + "a" * 40 + " tmp /tmp/claude-1000/x/scratchpad/pristine/out.png")
    b = ("Error: expect(locator).toBeChecked() failed at /tmp/qualification/anchor-src/frontend/browser/x.spec.js:280:9 "
         "http://127.0.0.1:18081/api/settings 2027-01-02T00:00:01Z run_id: 99 "
         "id 09f77fb742414d9f9533174eab1a9284 sha " + "b" * 40 + " tmp /private/var/folders/zz/q/out.png")
    assert fc.normalize_text(a) == fc.normalize_text(b)
    assert fc.normalize_text("assert '20670d5cec91...9af12e1505182' == '09f77fb74241...3174eab1a9284'") == \
        fc.normalize_text("assert 'b57c94cc37e7...0424a94dd3a37' == '17d6a1e0ee5f...f2e6b1cdb8b21'")
    # Semantic differences are never normalized away.
    assert fc.normalize_text("Expected: checked\nReceived: unchecked") != fc.normalize_text("Expected: checked\nReceived: checked")
    assert fc.normalize_text("expect(a).toBe(1)\nExpected: 1\nReceived: 2") != fc.normalize_text("expect(a).toBe(1)\nExpected: 1\nReceived: 3")
    assert fc.normalize_text("TypeError: x is undefined") != fc.normalize_text("ReferenceError: x is undefined")
    assert fc.normalize_text("Timeout: 8000ms") != fc.normalize_text("Timeout: 45000ms")


# The measured value a browser ordering matcher received and a CPython object address are
# volatile: one mechanism, one signature (observed splits: ledger observations of
# dashboard-decorative-pulse, section-navigator-index, ui-motion-navigation, test_v114_transfer_eta
# and the package/license fullmatch cases). Thresholds, equality operands, labels, versions, code
# lines and every pytest number are not: a pytest value is never judged incidental, computed or not.
def _ordering(received, *, matcher="toBeLessThan", expected="< 17.3646", code="expect(h).toBeLessThan(c * 0.99);"):
    return f"Error: expect(received).{matcher}(expected)\nExpected: {expected}\nReceived: {received}\n{code}"


def test_measured_values_of_one_mechanism_share_one_signature() -> None:
    assert len({fc.normalize_text(_ordering(value)) for value in ("17.39", "17.44", "17.49")}) == 1
    assert fc.normalize_text(_ordering("17.39")).split("\n")[2] == "Received: <measured>"
    for matcher in ("toBeGreaterThan", "toBeGreaterThanOrEqual", "toBeLessThan", "toBeLessThanOrEqual", "not.toBeLessThan"):
        assert fc.normalize_text(_ordering("2", matcher=matcher)) == fc.normalize_text(_ordering("1", matcher=matcher)), matcher
    assert fc.normalize_text(_ordering("2078.5999999999767", expected="< 1600")) == \
        fc.normalize_text(_ordering("2070.5999999999767", expected="< 1600"))
    generator = "failure|assert False\n+ where False = all(<generator object t.<locals>.<genexpr> at {}>)"
    assert fc.normalize_text(generator.format("0x7472705932a0")) == fc.normalize_text(generator.format("0x75640be2d490"))
    # Normalizing twice changes nothing (the ledger normalizes the classifier's signature again).
    for text in (_ordering("17.39"), generator.format("0x7472705932a0")):
        assert fc.normalize_text(fc.normalize_text(text)) == fc.normalize_text(text)


def test_meaningful_numbers_stay_distinct() -> None:
    # The threshold, the matcher, the code line and a non-finite received state.
    assert fc.normalize_text(_ordering("17.39")) != fc.normalize_text(_ordering("17.39", expected="< 18.5"))
    assert fc.normalize_text(_ordering("2", matcher="toBeLessThan")) != fc.normalize_text(_ordering("2", matcher="toBeGreaterThan"))
    assert fc.normalize_text(_ordering("2", code="expect(grow.between).toBeGreaterThanOrEqual(3);")) != \
        fc.normalize_text(_ordering("2", code="expect(shrink.between).toBeGreaterThanOrEqual(3);"))
    assert fc.normalize_text(_ordering("NaN")) != fc.normalize_text(_ordering("17.39"))
    assert fc.normalize_text(_ordering("Infinity")) != fc.normalize_text(_ordering("17.39"))
    # Equality matchers: a different received value is a different state, numeric or not.
    equal = "Error: expect(received).toBe(expected) // Object.is equality\nExpected: 3\nReceived: {}\nexpect(n).toBe(3);"
    assert fc.normalize_text(equal.format("2")) != fc.normalize_text(equal.format("4"))
    assert fc.normalize_text(equal.format("2.0000001")) != fc.normalize_text(equal.format("2.0000002"))
    # Labels a test prints to name its sub-case.
    label = "Error: help 1480->1640 at {}px a frame\nexpect(received).toBe(expected) // Object.is equality\nExpected: true\nReceived: false"
    assert fc.normalize_text(label.format("8")) != fc.normalize_text(label.format("16"))
    # pytest: integers, versions and short authored constants keep their values.
    assert fc.normalize_text("failure|AssertionError: assert '1.65.2' == '1.62.1'") != \
        fc.normalize_text("failure|AssertionError: assert '1.66.0' == '1.65.2'")
    assert fc.normalize_text("failure|assert 3 == 4") != fc.normalize_text("failure|assert 5 == 4")
    assert fc.normalize_text("failure|assert (0.9 <= (0.6 + 0.25))") != fc.normalize_text("failure|assert (0.9 <= (0.5 + 0.25))")
    assert fc.normalize_text("failure|assert '1.2.3456789' == 'x'") != fc.normalize_text("failure|assert '1.2.3456788' == 'x'")
    # pytest: no number is judged incidental -- not by its precision, not because pytest explains
    # it as computed, not in an ordering comparison. Each keeps its value, byte for byte.
    assert fc.normalize_text("failure|assert 0.1234567 == 0.5000001") != fc.normalize_text("failure|assert 0.7654321 == 0.5000002")
    assert fc.normalize_text("failure|assert 0.1234567 == 0.5000001") == "failure|assert 0.1234567 == 0.5000001"
    computed = "failure|assert {0} >= 0.9\n+ where {0} = float('{0}')"
    assert fc.normalize_text(computed.format("0.4")) != fc.normalize_text(computed.format("0.6"))
    timing = "failure|assert ({0} <= (0.6 + 0.25))\n+ where {0} = max([{1}, {0}, 0.5178826320000098])"
    assert fc.normalize_text(timing.format("2.2408094239999627", "0.5145047669999485")) == \
        timing.format("2.2408094239999627", "0.5145047669999485")
    assert fc.normalize_text(timing.format("2.2408094239999627", "0.5145047669999485")) != \
        fc.normalize_text(timing.format("1.0163327949999257", "0.5115004310000586"))   # ledger split kept
    explained = "failure|assert ({0} <= {1})\n+ where {0} = max([{0}])"
    assert fc.normalize_text(explained.format("0.9123456", "0.8500001")) != fc.normalize_text(explained.format("0.9123456", "0.8500002"))
    assert fc.normalize_text("failure|assert (0.9123456 <= 0.85)") != fc.normalize_text("failure|assert (0.9654321 <= 0.85)")
    rate = "failure|AssertionError: ({0}, {1})\nassert {0} >= ((4194304 - (1.25 * {1})) - 262144)"
    assert fc.normalize_text(rate.format("2917770.4545454546", "524980.3315167907")) != \
        fc.normalize_text(rate.format("2943993.0833333335", "523697.046986245"))   # no explanation: kept (ledger split remains)
    assert fc.normalize_text("failure|assert 2 >= 3\n+ where 2 = len([404, 503])") != \
        fc.normalize_text("failure|assert 1 >= 3\n+ where 1 = len([500])")
    explained_eq = "failure|assert {0} == 0.5\n+ where {0} = max([{0}])"
    assert fc.normalize_text(explained_eq.format("0.1234567")) != fc.normalize_text(explained_eq.format("0.7654321"))
    assert fc.normalize_text("failure|AssertionError: status 404") != fc.normalize_text("failure|AssertionError: status 503")
    # A long float anywhere else keeps its value.
    assert fc.normalize_text("Error: ratio 0.5145047669999485") != fc.normalize_text("Error: ratio 0.5115004310000586")
    # An address is only CPython's "<... at 0x...>" form.
    assert fc.normalize_text("failure|assert 0x7472705932a0 == 0") != fc.normalize_text("failure|assert 0x75640be2d490 == 0")


def test_a_reproduction_with_another_measured_value_is_the_same_failure() -> None:
    # The candidate-vs-anchor comparison counts it as a reproduction, not as an "other" failure.
    full = fc.normalize_text(_ordering("17.39"))
    runs = [fc.Outcome("c", "failed", fc.normalize_text(_ordering("17.44"))),
            fc.Outcome("c", "failed", fc.normalize_text(_ordering("17.39", expected="< 18.5"))),
            fc.Outcome("c", "passed")]
    assert fc._split(runs, full) == (3, 1, 1)


def test_browser_signature_ignores_call_log_and_stack_but_not_assertion_or_code_line() -> None:
    def signature(error):
        document = pw_doc([(CASE_FILE, CASE_TITLE, error)])
        outcome = [o for o in _outcomes(document) if o.status == "failed"][0]
        return outcome.signature

    same_a = signature(pw_error("expect(x) failed\nExpected: 1\nReceived: 2", "await expect(x).toBe(1);", call_log="19 × waiting"))
    same_b = signature(pw_error("expect(x) failed\nExpected: 1\nReceived: 2", "await expect(x).toBe(1);", call_log="3 × different noise"))
    assert same_a == same_b
    assert same_a != signature(pw_error("expect(x) failed\nExpected: 1\nReceived: 3", "await expect(x).toBe(1);"))
    assert same_a != signature(pw_error("expect(x) failed\nExpected: 1\nReceived: 2", "await expect(y).toBe(1);"))
    with_stack = {"message": "TypeError: boom\n    at rect (eval at evaluate (:311:30))\n    at /home/runner/a.spec.js:343:30", "snippet": ""}
    without_stack = {"message": "TypeError: boom\n    at /tmp/other/b.spec.js:12:1", "snippet": ""}
    assert signature(with_stack) == signature(without_stack)


def _outcomes(document: dict):
    parsed = fc.ParsedResults()
    for suite in document["suites"]:
        fc._walk_playwright(suite, [], parsed.outcomes, suite["file"])
    return parsed.outcomes


# --------------------------------------------------------------------------------------
# The classification matrix, browser domain.
# --------------------------------------------------------------------------------------
def test_clean_suite_is_pass(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=passing(), candidate_runs=[], anchor_runs=[], exit_code=0, missing_anchor=True)
    result = classify(tmp_path, "browser", candidate, anchor, anchor_sha=fc.UNRESOLVED_ANCHOR)
    assert result["classification"] == "PASS" and result["exit_code"] == 0
    assert result["candidate_sha"] == CANDIDATE and result["anchor_sha"] == fc.UNRESOLVED_ANCHOR


def test_candidate_failure_with_clean_anchor_is_candidate_regression(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 7 + [passing()] * 1,
                               anchor_runs=[passing()] * RUNS)
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "CANDIDATE_REGRESSION" and result["exit_code"] == 20
    case = result["cases"][0]
    assert (case["candidate_reproductions"], case["candidate_runs"], case["anchor_reproductions"], case["anchor_runs"]) == (7, 8, 0, 8)
    assert case["specificity_p_value"] <= fc.SPECIFICITY_ALPHA and not case["needs_discriminator"]
    assert result["candidate_runs"] == 8 and result["anchor_runs"] == 8


def test_same_signature_on_candidate_and_anchor_is_anchor_reproduced_flake_and_fails(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 2 + [passing()] * 6,
                               anchor_runs=[failing()] * 1 + [passing()] * 7)
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "ANCHOR_REPRODUCED_FLAKE" and result["exit_code"] == 21
    assert result["classification"] not in fc.NON_BLOCKING and result["known_flake_matches"] == []


def _flake_registry(tmp_path, signature, **overrides):
    return registry_file(tmp_path, [entry(failure_signature=signature, **overrides)])


def _known_signature() -> str:
    return _outcomes(pw_doc(failing()))[0].signature


def test_active_registry_plus_current_anchor_reproduction_is_known_flake(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5,
                               anchor_runs=[failing()] * 2 + [passing()] * 6)
    for signature in (_known_signature(), fc.signature_id(_known_signature())):
        result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, signature))
        assert result["classification"] == "KNOWN_FLAKE" and result["exit_code"] == 10
        assert result["known_flake_matches"] == ["example-flake"] and result["cases"][0]["known_flake_id"] == "example-flake"
    assert "WARNING" in fc.render_summary(result) and "KNOWN_FLAKE" in fc.render_summary(result)


def test_expired_registry_entry_is_not_known_flake(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5,
                               anchor_runs=[failing()] * 2 + [passing()] * 6)
    result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, _known_signature(), expires="2026-09-18"))
    assert result["classification"] == "ANCHOR_REPRODUCED_FLAKE"
    assert result["registry"]["active_entries"] == 0 and "expired" in result["registry"]["rejected_entries"][0]["reason"]


def test_registry_match_without_anchor_reproduction_is_not_known_flake(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 8,
                               anchor_runs=[passing()] * RUNS)
    result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, _known_signature()))
    assert result["classification"] == "CANDIDATE_REGRESSION" and result["known_flake_matches"] == []


def test_registry_entry_never_waives_a_different_failure_signature(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(OTHER), candidate_runs=[failing(OTHER)] * 3 + [passing()] * 5,
                               anchor_runs=[failing(OTHER)] * 2 + [passing()] * 6)
    result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, _known_signature()))
    assert result["classification"] == "ANCHOR_REPRODUCED_FLAKE" and result["known_flake_matches"] == []
    other_test = registry_file(tmp_path, [entry(failure_signature=_outcomes(pw_doc(failing(OTHER)))[0].signature, case=f"b.spec.js{SEP}other")])
    assert classify(tmp_path, "browser", candidate, anchor, registry=other_test)["classification"] == "ANCHOR_REPRODUCED_FLAKE"


def test_different_signatures_on_candidate_and_anchor_are_not_known_flake(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(BAD), candidate_runs=[failing(BAD)] * 8,
                               anchor_runs=[failing(OTHER)] * 3 + [passing()] * 5)
    result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, _known_signature()))
    assert result["classification"] == "CANDIDATE_REGRESSION" and "different signature" in result["reason"]
    assert result["classification"] != "KNOWN_FLAKE"


def test_known_flake_needs_every_failing_case_to_be_covered(tmp_path) -> None:
    two = [(CASE_FILE, CASE_TITLE, BAD), (CASE_FILE, "second", OTHER)]
    rest_pass = [(CASE_FILE, CASE_TITLE, None), (CASE_FILE, "second", None)]
    candidate, anchor = layout(tmp_path, "browser", full=two, candidate_runs=[two] * 2 + [rest_pass] * 6, anchor_runs=[two] * 2 + [rest_pass] * 6)
    result = classify(tmp_path, "browser", candidate, anchor, registry=_flake_registry(tmp_path, _known_signature()))
    assert result["classification"] == "ANCHOR_REPRODUCED_FLAKE"
    assert sorted(case["verdict"] for case in result["cases"]) == ["ANCHOR_REPRODUCED_FLAKE", "KNOWN_FLAKE"]


def test_too_many_failing_cases_is_inconclusive_without_needing_any_run(tmp_path) -> None:
    many = [(CASE_FILE, f"case {n}", BAD) for n in range(fc.MAX_CASES_TO_CLASSIFY + 1)]
    candidate, anchor = layout(tmp_path, "browser", full=many, candidate_runs=[], anchor_runs=[], missing_anchor=True)
    result = classify(tmp_path, "browser", candidate, anchor, anchor_sha=fc.UNRESOLVED_ANCHOR)
    assert result["classification"] == "INCONCLUSIVE" and "exceed the classification budget" in result["reason"]
    plan_doc = tmp_path / "plan.json"
    code = fc.main(["plan", "--domain", "browser", "--candidate-results", str(candidate), "--output-json", str(plan_doc), "--output-tsv", str(tmp_path / "plan.tsv")])
    assert code == fc.PLAN_OVER_BUDGET and (tmp_path / "plan.tsv").read_text() == ""


@pytest.mark.parametrize("scenario", ["unresolved", "missing_dir", "infra_sentinel", "same_sha", "zero_sha", "candidate_infra", "corrupt_run"])
def test_missing_or_unusable_anchor_is_infrastructure_failure(tmp_path, scenario) -> None:
    kwargs = dict(full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5, anchor_runs=[failing()] * 2 + [passing()] * 6)
    anchor_sha = ANCHOR
    if scenario == "unresolved":
        anchor_sha = fc.UNRESOLVED_ANCHOR
    elif scenario == "missing_dir":
        kwargs["missing_anchor"] = True
    elif scenario == "infra_sentinel":
        kwargs["anchor_infra"] = "could not build the anchor image from its own tree"
    elif scenario == "same_sha":
        anchor_sha = CANDIDATE
    elif scenario == "zero_sha":
        anchor_sha = fc.ZERO_SHA
    elif scenario == "candidate_infra":
        kwargs["candidate_infra"] = "candidate runtime pair did not become healthy"
    candidate, anchor = layout(tmp_path, "browser", **kwargs)
    if scenario == "corrupt_run":
        (anchor / "isolated" / "case.0.json").write_text("{truncated", encoding="utf-8")
    result = classify(tmp_path, "browser", candidate, anchor, anchor_sha=anchor_sha)
    assert result["classification"] == "INFRASTRUCTURE_FAILURE" and result["exit_code"] == 23
    assert "flake" not in result["reason"].lower().replace("flaky", "")


def test_infrastructure_failure_outranks_other_case_verdicts(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5,
                               anchor_runs=[], anchor_infra="anchor checkout failed")
    assert classify(tmp_path, "browser", candidate, anchor)["classification"] == "INFRASTRUCTURE_FAILURE"


def test_candidate_failure_that_disappears_with_clean_anchor_is_inconclusive(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[passing()] * RUNS, anchor_runs=[passing()] * RUNS)
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "INCONCLUSIVE" and "did not reproduce" in result["reason"]


@pytest.mark.parametrize("build,reason", [
    (lambda tmp: layout(tmp, "browser", full=failing(), candidate_runs=[failing()] * 2, anchor_runs=[passing()] * 3), "only 3 of 8"),
    (lambda tmp: layout(tmp, "browser", full=failing(), candidate_runs=[failing()] * 2, anchor_runs=[]), "no anchor isolated runs"),
    (lambda tmp: layout(tmp, "browser", full=failing(), candidate_runs=[], anchor_runs=[passing()] * RUNS), "no candidate isolated runs"),
    (lambda tmp: layout(tmp, "browser", full=failing(), candidate_runs=[failing()] * 2, anchor_runs=[passing()] * RUNS, budget_exhausted=True), "wall-time"),
    (lambda tmp: layout(tmp, "browser", full=failing(BAD), candidate_runs=[failing(OTHER)] * 3 + [passing()] * 5, anchor_runs=[passing()] * RUNS), "different signature than the full run"),
])
def test_missing_or_partial_evidence_is_inconclusive_never_a_verdict(tmp_path, build, reason) -> None:
    candidate, anchor = build(tmp_path)
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "INCONCLUSIVE" and reason in result["reason"]


def test_full_run_evidence_rules(tmp_path) -> None:
    # No exit code recorded -> required logs missing (INCONCLUSIVE); nonzero exit without a failing case -> infra.
    candidate, anchor = layout(tmp_path, "browser", full=passing(), candidate_runs=[], anchor_runs=[], exit_code=0, missing_anchor=True)
    (candidate / "full" / "exit_code.txt").unlink()
    assert classify(tmp_path, "browser", candidate, anchor)["classification"] == "INCONCLUSIVE"
    (candidate / "full" / "exit_code.txt").write_text("2", encoding="utf-8")
    result = classify(tmp_path, "browser", candidate, anchor)
    assert result["classification"] == "INFRASTRUCTURE_FAILURE" and "exited 2" in result["reason"]
    assert classify(tmp_path, "browser", None, None)["classification"] == "INCONCLUSIVE"
    empty = tmp_path / "empty"
    (empty / "full").mkdir(parents=True)
    assert classify(tmp_path, "browser", empty, None)["classification"] == "INCONCLUSIVE"


def test_a_later_isolated_success_never_erases_the_original_full_suite_failure(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=[passing()] * RUNS, anchor_runs=[passing()] * RUNS)
    registry = registry_file(tmp_path, [])
    before = _tree_digest(tmp_path)
    result = classify(tmp_path, "browser", candidate, anchor, registry=registry)
    assert result["classification"] != "PASS" and result["classification"] in fc.CLASSIFICATIONS
    assert [case["id"] for case in result["cases"]] == [f"{CASE_FILE}{SEP}{CASE_TITLE}"]
    assert _tree_digest(tmp_path) == before, "classification must not modify the recorded evidence"


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode() + path.read_bytes())
    return digest.hexdigest()


def test_ansi_and_environment_noise_do_not_split_the_same_failure(tmp_path) -> None:
    ansi = pw_error("expect(locator).toBeFocused() failed\n\nExpected: focused\nReceived: inactive", "await expect(remove).toBeFocused();")
    ansi["message"] = ansi["message"].replace("Expected:", "\x1b[2mExpected:\x1b[22m").replace("failed", "failed at http://127.0.0.1:8081/x /tmp/a/b.png")
    anchor_side = dict(BAD)
    anchor_side["message"] = anchor_side["message"].replace("failed", "failed at http://127.0.0.1:18081/x /tmp/zzz/c.png")
    candidate, anchor = layout(tmp_path, "browser", full=failing(ansi), candidate_runs=[failing(ansi)] * 2 + [passing()] * 6,
                               anchor_runs=[failing(anchor_side)] * 2 + [passing()] * 6)
    assert classify(tmp_path, "browser", candidate, anchor)["classification"] == "ANCHOR_REPRODUCED_FLAKE"


# --------------------------------------------------------------------------------------
# pytest domain.
# --------------------------------------------------------------------------------------
PY_FILE, PY_CLASS, PY_NAME = "tests/test_universal_lifecycle.py", "tests.test_universal_lifecycle", "test_mirror"
PY_FAIL = "AssertionError: assert '20670d5cec91...9af12e1505182' == '09f77fb74241...3174eab1a9284'"
PY_FAIL_OTHER = "AssertionError: assert 1 == 2"


def py_case(message=PY_FAIL, name=PY_NAME, classname=PY_CLASS):
    return [(PY_FILE, classname, name, message)]


def py_ok(name=PY_NAME, classname=PY_CLASS):
    return [(PY_FILE, classname, name, None)]


def test_pytest_domain_classification_matrix(tmp_path) -> None:
    node = f"{PY_FILE}::{PY_NAME}"
    candidate, anchor = layout(tmp_path / "reg", "pytest", full=py_case(), candidate_runs=[py_case()] * 8, anchor_runs=[py_ok()] * RUNS)
    result = classify(tmp_path / "reg", "pytest", candidate, anchor)
    assert result["classification"] == "CANDIDATE_REGRESSION" and result["cases"][0]["id"] == node

    both, anchor2 = layout(tmp_path / "both", "pytest", full=py_case(), candidate_runs=[py_case()] * 2 + [py_ok()] * 6,
                           anchor_runs=[py_case("AssertionError: assert 'b57c94cc37e7...0424a94dd3a37' == '17d6a1e0ee5f...f2e6b1cdb8b21'")] + [py_ok()] * 7)
    assert classify(tmp_path / "both", "pytest", both, anchor2)["classification"] == "ANCHOR_REPRODUCED_FLAKE"

    signature = fc.parse_junit_xml(both / "full" / "results.xml").outcomes[0].signature
    known = registry_file(tmp_path / "both", [entry(domain="pytest", case=node, failure_signature=signature)])
    assert classify(tmp_path / "both", "pytest", both, anchor2, registry=known)["classification"] == "KNOWN_FLAKE"

    diff, anchor3 = layout(tmp_path / "diff", "pytest", full=py_case(), candidate_runs=[py_case()] * 8, anchor_runs=[py_case(PY_FAIL_OTHER)] * 3 + [py_ok()] * 5)
    assert classify(tmp_path / "diff", "pytest", diff, anchor3)["classification"] == "CANDIDATE_REGRESSION"

    clean, _ = layout(tmp_path / "clean", "pytest", full=py_ok(), candidate_runs=[], anchor_runs=[], exit_code=0, missing_anchor=True)
    assert classify(tmp_path / "clean", "pytest", clean, None, anchor_sha=fc.UNRESOLVED_ANCHOR)["classification"] == "PASS"

    many, _ = layout(tmp_path / "many", "pytest", full=[(PY_FILE, PY_CLASS, f"test_{n}", PY_FAIL) for n in range(4)], candidate_runs=[], anchor_runs=[], missing_anchor=True)
    assert classify(tmp_path / "many", "pytest", many, None)["classification"] == "INCONCLUSIVE"

    unusable, none = layout(tmp_path / "noanchor", "pytest", full=py_case(), candidate_runs=[py_case()] * 3, anchor_runs=[], missing_anchor=True)
    assert classify(tmp_path / "noanchor", "pytest", unusable, none)["classification"] == "INFRASTRUCTURE_FAILURE"


def test_pytest_node_ids_include_classes_params_and_are_uuid_independent(tmp_path) -> None:
    xml = junit_doc([
        (PY_FILE, PY_CLASS + ".TestGroup", "test_in_class", "AssertionError: boom"),
        (PY_FILE, PY_CLASS, "test_param[a-1]", "ValueError: bad"),
        (PY_FILE, PY_CLASS, "test_ok", None),
    ])
    path = tmp_path / "r.xml"
    path.write_text(xml, encoding="utf-8")
    parsed = fc.parse_junit_xml(path)
    assert [(o.case_id, o.status) for o in parsed.outcomes] == [
        (f"{PY_FILE}::TestGroup::test_in_class", "failed"),
        (f"{PY_FILE}::test_param[a-1]", "failed"),
        (f"{PY_FILE}::test_ok", "passed"),
    ]


# --------------------------------------------------------------------------------------
# CLI contract and exit codes.
# --------------------------------------------------------------------------------------
def _cli(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(CLASSIFIER_PATH), *args], capture_output=True, text=True)


def _classify_cli(tmp_path, candidate, anchor, registry, *, anchor_sha=ANCHOR) -> tuple[subprocess.CompletedProcess, dict, str]:
    out_json, out_md = tmp_path / "out.json", tmp_path / "out.md"
    done = _cli("classify", "--domain", "browser", "--candidate-sha", CANDIDATE, "--anchor-sha", anchor_sha,
                "--candidate-results", str(candidate), "--anchor-results", str(anchor), "--registry", str(registry),
                "--output-json", str(out_json), "--output-summary", str(out_md), "--today", TODAY.isoformat(), "--current-version", "1.0.12")
    return done, json.loads(out_json.read_text()), out_md.read_text()


def test_classify_cli_exit_codes_and_output_schema(tmp_path) -> None:
    expectations = {}
    layouts = {
        "PASS": dict(full=passing(), candidate_runs=[], anchor_runs=[], exit_code=0),
        "CANDIDATE_REGRESSION": dict(full=failing(), candidate_runs=[failing()] * 8, anchor_runs=[passing()] * RUNS),
        "ANCHOR_REPRODUCED_FLAKE": dict(full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5, anchor_runs=[failing()] * 2 + [passing()] * 6),
        "INCONCLUSIVE": dict(full=failing(), candidate_runs=[passing()] * RUNS, anchor_runs=[passing()] * RUNS),
        "INFRASTRUCTURE_FAILURE": dict(full=failing(), candidate_runs=[failing()] * 3, anchor_runs=[], anchor_infra="anchor build failed"),
    }
    for name, kwargs in layouts.items():
        base = tmp_path / name
        candidate, anchor = layout(base, "browser", **kwargs)
        anchor = anchor or (base / "anchor")
        done, document, summary = _classify_cli(base, candidate, anchor, registry_file(base, []))
        expectations[name] = done.returncode
        assert document["classification"] == name and done.returncode == fc.EXIT_CODES[name]
        assert {"classification", "candidate_sha", "anchor_sha", "cases", "known_flake_matches", "reason", "candidate_runs", "anchor_runs"} <= set(document)
        assert document["candidate_sha"] == CANDIDATE and document["anchor_sha"] == ANCHOR
        assert name in summary and CANDIDATE in summary and ANCHOR in summary
    base = tmp_path / "KNOWN"
    candidate, anchor = layout(base, "browser", full=failing(), candidate_runs=[failing()] * 3 + [passing()] * 5, anchor_runs=[failing()] * 2 + [passing()] * 6)
    done, document, _ = _classify_cli(base, candidate, anchor, _flake_registry(base, _known_signature()))
    assert done.returncode == 10 and document["classification"] == "KNOWN_FLAKE"
    assert expectations == {"PASS": 0, "CANDIDATE_REGRESSION": 20, "ANCHOR_REPRODUCED_FLAKE": 21, "INCONCLUSIVE": 22, "INFRASTRUCTURE_FAILURE": 23}
    assert _cli("classify", "--domain", "browser", "--candidate-sha", "nothex", "--anchor-sha", ANCHOR, "--candidate-results", "x",
                "--anchor-results", "y", "--registry", "z", "--output-json", str(tmp_path / "a"), "--output-summary", str(tmp_path / "b")).returncode == 2
    assert _cli("classify", "--domain", "cypress").returncode == 2


def test_plan_cli_exit_codes_and_execution_selectors(tmp_path) -> None:
    def run(base, **kwargs):
        candidate, _ = layout(base, "browser", candidate_runs=[], anchor_runs=[], missing_anchor=True, **kwargs)
        done = _cli("plan", "--domain", "browser", "--candidate-results", str(candidate), "--output-json", str(base / "plan.json"), "--output-tsv", str(base / "plan.tsv"))
        return done.returncode, json.loads((base / "plan.json").read_text()), (base / "plan.tsv").read_text()

    code, document, tsv = run(tmp_path / "clean", full=passing(), exit_code=0)
    assert code == fc.PLAN_NO_FAILURES and tsv == "" and document["failed"] == 0
    code, document, tsv = run(tmp_path / "one", full=[(CASE_FILE, "it's [odd] (title)", BAD)] + passing(), exit_code=1)
    assert code == fc.PLAN_WITHIN_BUDGET and document["distinct_failures"] == 1 and document["passed"] == 1
    slug, file, pattern, run_timeout = tsv.rstrip("\n").split("\t")
    assert file == CASE_FILE and re.fullmatch(pattern, "it's [odd] (title)") and slug == document["failing_cases"][0]["slug"]
    assert int(run_timeout) == document["failing_cases"][0]["run_timeout_seconds"] > 0
    code, _, _ = run(tmp_path / "crash", full=passing(), exit_code=137)
    assert code == fc.PLAN_UNUSABLE
    plan_missing = _cli("plan", "--domain", "pytest", "--candidate-results", str(tmp_path / "nothing"), "--output-json", str(tmp_path / "m.json"))
    assert plan_missing.returncode == fc.PLAN_UNUSABLE


def test_pytest_plan_emits_exact_node_ids(tmp_path) -> None:
    candidate, _ = layout(tmp_path, "pytest", full=py_case() + py_ok("test_other"), candidate_runs=[], anchor_runs=[], missing_anchor=True)
    done = _cli("plan", "--domain", "pytest", "--candidate-results", str(candidate), "--output-json", str(tmp_path / "p.json"), "--output-tsv", str(tmp_path / "p.tsv"))
    assert done.returncode == fc.PLAN_WITHIN_BUDGET
    assert (tmp_path / "p.tsv").read_text().rstrip("\n").split("\t")[1] == f"{PY_FILE}::{PY_NAME}"


def test_metadata_cli_publishes_identity(tmp_path) -> None:
    summary = tmp_path / "summary.md"
    done = _cli("metadata", "--candidate-sha", CANDIDATE, "--anchor-sha", ANCHOR, "--event", "push", "--run-id", "12345",
                "--workflow", "Tests", "--output-json", str(tmp_path / "meta.json"), "--summary-file", str(summary))
    assert done.returncode == 0
    for text in (summary.read_text(), done.stdout):
        for line in (f"CANDIDATE_SHA={CANDIDATE}", f"QUALIFICATION_ANCHOR_SHA={ANCHOR}", "EVENT=push", "WORKFLOW_RUN_ID=12345"):
            assert line in text
    meta = json.loads((tmp_path / "meta.json").read_text())
    assert meta["candidate_sha"] == CANDIDATE and meta["qualification_anchor_sha"] == ANCHOR and meta["workflow_run_id"] == "12345"
    unresolved = _cli("metadata", "--candidate-sha", CANDIDATE, "--anchor-sha", fc.UNRESOLVED_ANCHOR, "--anchor-reason", "push has no previous tip",
                      "--event", "push", "--run-id", "1", "--output-json", str(tmp_path / "m2.json"))
    assert "WARNING" in unresolved.stdout and "INFRASTRUCTURE_FAILURE" in unresolved.stdout


def test_validate_registry_cli_exit_codes(tmp_path) -> None:
    ok = registry_file(tmp_path, [entry()])
    assert _cli("validate-registry", "--registry", str(ok), "--today", TODAY.isoformat(), "--current-version", "1.0.12").returncode == 0
    bad = registry_file(tmp_path, [entry(expires="2026-01-01")])
    assert _cli("validate-registry", "--registry", str(bad), "--today", TODAY.isoformat()).returncode == fc.REGISTRY_INVALID


# --------------------------------------------------------------------------------------
# Evidentiary semantics: CANDIDATE_REGRESSION must discriminate candidate from anchor.
# Modeled on the failure found while building this classifier: candidate 1/8 vs anchor 0/8
# was reported as a regression although candidate and anchor were identical code and the
# test fails ~4% of the time on the anchor too.
# --------------------------------------------------------------------------------------
STAGE2 = RUNS + fc.DISCRIMINATOR_RUNS_PER_REF


def sample(failures: int, runs: int, error=BAD):
    return [failing(error)] * failures + [passing()] * (runs - failures)


def _pooled(tmp_path, *, cand, anchor, registry=None, domain="browser"):
    """cand/anchor are (failures, runs); the full run always failed with BAD."""
    candidate, anchor_dir = layout(tmp_path, "browser", full=failing(), candidate_runs=sample(*cand), anchor_runs=sample(*anchor))
    return classify(tmp_path, "browser", candidate, anchor_dir, registry=registry), candidate, anchor_dir


def test_specificity_test_is_exact_deterministic_and_monotonic() -> None:
    p = fc.specificity_p_value
    assert p(8, 8, 0, 8) == pytest.approx(1 / 12870)
    assert p(1, 8, 0, 8) == pytest.approx(0.5)
    assert p(0, 8, 0, 8) == 1.0 and p(3, 0, 0, 8) == 1.0 and p(3, 8, 0, 0) == 1.0
    assert p(3, 8, 0, 8) == pytest.approx(56 / 560)
    # the candidate must fail clearly more than the anchor: equal rates never discriminate
    assert p(4, 8, 4, 8) > 0.5 and p(1, 24, 1, 24) > 0.5
    fixed_anchor = [p(k, 8, 0, 8) for k in range(1, 9)]
    assert fixed_anchor == sorted(fixed_anchor, reverse=True)
    # first-stage bar at alpha=0.01: >= 6/8 against a clean anchor discriminates, 5/8 does not
    assert p(6, 8, 0, 8) <= fc.SPECIFICITY_ALPHA < p(5, 8, 0, 8)
    # after the bounded second stage: >= 7/24 discriminates, 6/24 does not
    assert p(7, 24, 0, 24) <= fc.SPECIFICITY_ALPHA < p(6, 24, 0, 24)


def test_sparse_first_stage_evidence_is_inconclusive_never_candidate_regression(tmp_path) -> None:
    result, candidate, anchor = _pooled(tmp_path, cand=(1, 8), anchor=(0, 8))
    assert result["classification"] == "INCONCLUSIVE" and result["exit_code"] == 22
    assert result["classification"] != "CANDIDATE_REGRESSION"
    case = result["cases"][0]
    assert (case["candidate_reproductions"], case["candidate_runs"], case["anchor_reproductions"], case["anchor_runs"]) == (1, 8, 0, 8)
    assert case["specificity_p_value"] == pytest.approx(0.5) and case["needs_discriminator"] is True
    assert case["id"] == f"{CASE_FILE}{SEP}{CASE_TITLE}" and result["discriminator_needed"] == [case["id"]]
    assert "do not establish candidate specificity" in result["reason"] and "rare pre-existing failure" in result["reason"]
    summary = fc.render_summary(result)
    assert "NOT a candidate regression" in summary and "do not change candidate source" in summary


def _discriminate_cli(tmp_path, candidate, anchor, domain="browser") -> tuple[int, str]:
    tsv = tmp_path / "discriminate.tsv"
    done = _cli("discriminate", "--domain", domain, "--candidate-sha", CANDIDATE, "--anchor-sha", ANCHOR,
                "--candidate-results", str(candidate), "--anchor-results", str(anchor),
                "--registry", str(registry_file(tmp_path, [])), "--output-tsv", str(tsv))
    return done.returncode, tsv.read_text()


def test_discriminate_lists_only_the_affected_case_and_cannot_loop(tmp_path) -> None:
    # only the case whose evidence cannot discriminate is listed: A fails 1/8 vs 0/8, B fails 8/8 vs 0/8
    mixed = [(CASE_FILE, CASE_TITLE, BAD), (CASE_FILE, "second", OTHER)]
    clean = [(CASE_FILE, CASE_TITLE, None), (CASE_FILE, "second", None)]
    candidate, anchor = layout(tmp_path / "s1", "browser", full=mixed,
                               candidate_runs=[mixed] + [[(CASE_FILE, CASE_TITLE, None), (CASE_FILE, "second", OTHER)]] * 7,
                               anchor_runs=[clean] * 8)
    code, tsv = _discriminate_cli(tmp_path / "s1", candidate, anchor)
    assert code == fc.DISCRIMINATOR_NEEDED == 14
    rows = tsv.rstrip("\n").split("\n")
    assert len(rows) == 1 and rows[0].split("\t")[2] == re.escape(CASE_TITLE) and "second" not in rows[0]
    # sparse case: 1/8 vs 0/8 needs the second stage
    sparse_cand, sparse_anchor = layout(tmp_path / "s2", "browser", full=failing(), candidate_runs=sample(1, 8), anchor_runs=sample(0, 8))
    code, tsv = _discriminate_cli(tmp_path / "s2", sparse_cand, sparse_anchor)
    slug, file, pattern, _run_timeout = tsv.rstrip("\n").split("\t")
    assert code == 14 and file == CASE_FILE and re.fullmatch(pattern, CASE_TITLE) and slug == fc.slugify(f"{CASE_FILE}{SEP}{CASE_TITLE}")
    # the second stage is spent once: pooled evidence never asks for another
    spent_cand, spent_anchor = layout(tmp_path / "s3", "browser", full=failing(), candidate_runs=sample(2, STAGE2), anchor_runs=sample(0, STAGE2))
    code, tsv = _discriminate_cli(tmp_path / "s3", spent_cand, spent_anchor)
    assert code == 0 and tsv == ""
    # a discriminating first stage, a clean candidate, and an infrastructure failure need no second stage
    for name, kwargs in {
        "clear": dict(candidate_runs=sample(8, 8), anchor_runs=sample(0, 8)),
        "clean": dict(candidate_runs=sample(0, 8), anchor_runs=sample(0, 8)),
        "infra": dict(candidate_runs=sample(1, 8), anchor_runs=[], anchor_infra="anchor build failed"),
    }.items():
        cand_dir, anch_dir = layout(tmp_path / name, "browser", full=failing(), **kwargs)
        assert _discriminate_cli(tmp_path / name, cand_dir, anch_dir)[0] == 0, name


def test_pytest_discriminate_emits_the_exact_node_id(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "pytest", full=py_case(), candidate_runs=[py_case()] + [py_ok()] * 7, anchor_runs=[py_ok()] * 8)
    code, tsv = _discriminate_cli(tmp_path, candidate, anchor, domain="pytest")
    assert code == 14 and tsv.rstrip("\n").split("\t")[1] == f"{PY_FILE}::{PY_NAME}"
    result = classify(tmp_path, "pytest", candidate, anchor)
    assert result["classification"] == "INCONCLUSIVE" and result["discriminator_needed"] == [f"{PY_FILE}::{PY_NAME}"]


def test_clearly_candidate_specific_evidence_is_a_regression_on_the_fast_path_and_after_the_bounded_stage(tmp_path) -> None:
    fast, _, _ = _pooled(tmp_path / "fast", cand=(8, 8), anchor=(0, 8))
    assert fast["classification"] == "CANDIDATE_REGRESSION" and fast["cases"][0]["needs_discriminator"] is False
    # 4/8 vs 0/8 is not yet discriminating; after the bounded stage 12/24 vs 0/24 is
    first, _, _ = _pooled(tmp_path / "first", cand=(4, 8), anchor=(0, 8))
    assert first["classification"] == "INCONCLUSIVE" and first["cases"][0]["needs_discriminator"] is True
    staged, _, _ = _pooled(tmp_path / "staged", cand=(12, STAGE2), anchor=(0, STAGE2))
    assert staged["classification"] == "CANDIDATE_REGRESSION" and staged["exit_code"] == 20
    assert staged["cases"][0]["specificity_p_value"] <= fc.SPECIFICITY_ALPHA and staged["discriminator_needed"] == []
    assert "discriminate candidate from anchor" in staged["reason"]


def test_a_rare_common_flake_observed_on_the_anchor_in_the_bounded_stage_is_not_a_candidate_regression(tmp_path) -> None:
    result, _, _ = _pooled(tmp_path / "plain", cand=(4, STAGE2), anchor=(1, STAGE2))
    assert result["classification"] == "ANCHOR_REPRODUCED_FLAKE" and result["exit_code"] == 21
    known, _, _ = _pooled(tmp_path / "known", cand=(4, STAGE2), anchor=(1, STAGE2),
                          registry=registry_file(tmp_path / "known", [entry(failure_signature=_known_signature())]))
    assert known["classification"] == "KNOWN_FLAKE" and known["known_flake_matches"] == ["example-flake"]
    # a registry entry alone still never waives a failure the anchor did not reproduce
    weak, _, _ = _pooled(tmp_path / "weak_reg", cand=(1, 8), anchor=(0, 8),
                         registry=registry_file(tmp_path / "weak_reg", [entry(failure_signature=_known_signature())]))
    assert weak["classification"] == "INCONCLUSIVE" and weak["known_flake_matches"] == []


def test_weak_evidence_stays_inconclusive_after_the_bounded_stage(tmp_path) -> None:
    for candidate_failures in (1, 3, 6):
        result, candidate, anchor = _pooled(tmp_path / str(candidate_failures), cand=(candidate_failures, STAGE2), anchor=(0, STAGE2))
        assert result["classification"] == "INCONCLUSIVE", candidate_failures
        assert result["cases"][0]["needs_discriminator"] is False and "already spent" in result["reason"]
        assert _discriminate_cli(tmp_path / str(candidate_failures), candidate, anchor)[0] == 0
    strong, _, _ = _pooled(tmp_path / "7", cand=(7, STAGE2), anchor=(0, STAGE2))
    assert strong["classification"] == "CANDIDATE_REGRESSION"


def test_a_failed_full_run_with_no_candidate_reproduction_is_inconclusive_and_preserves_the_failure(tmp_path) -> None:
    result, candidate, anchor = _pooled(tmp_path, cand=(0, STAGE2), anchor=(0, STAGE2))
    assert result["classification"] == "INCONCLUSIVE" and "did not reproduce" in result["reason"]
    case = result["cases"][0]
    assert case["id"] == f"{CASE_FILE}{SEP}{CASE_TITLE}" and case["signature"] and case["needs_discriminator"] is False
    assert result["discriminator_needed"] == [] and _discriminate_cli(tmp_path, candidate, anchor)[0] == 0
    assert json.loads((candidate / "full" / "results.json").read_text())["stats"]["unexpected"] == 1


def test_the_discovered_scenario_exits_22_through_the_cli_not_20(tmp_path) -> None:
    candidate, anchor = layout(tmp_path, "browser", full=failing(), candidate_runs=sample(1, 8), anchor_runs=sample(0, 8))
    done, document, summary = _classify_cli(tmp_path, candidate, anchor, registry_file(tmp_path, []))
    assert done.returncode == 22 and document["classification"] == "INCONCLUSIVE"
    assert document["discriminator_needed"] and "NOT a candidate regression" in summary


def test_workflows_run_the_bounded_second_stage_once_and_never_in_a_loop() -> None:
    for path, domain in ((TESTS_WORKFLOW, "pytest"), (BROWSER_WORKFLOW, "browser")):
        lines = _loop_depths(_runs(path))
        calls = [(depth, line) for depth, line in lines if f"discriminate --domain {domain}" in line]
        assert len(calls) == 1 and calls[0][0] == 0, path.name
        text = _runs(path)
        assert text.count('"$DISCRIMINATOR_RUNS_PER_REF"') == 1 and text.index("discriminate --domain") > text.index("plan --domain")
        # the second-stage runs are gated on the classifier's own exit code
        assert '[ "$?" -eq 14 ]' in text
        # the classifier owns the decision: no verdict logic or thresholds in shell
        assert "specificity" not in text.lower() and "alpha" not in text.lower()


def test_documentation_states_the_evidentiary_rule() -> None:
    doc = " ".join(DOC.read_text(encoding="utf-8").split())
    claude = " ".join((ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())
    for text in (doc, claude):
        assert "CANDIDATE_REGRESSION is an evidence-backed discrimination" in text
        assert "not merely \"candidate happened to fail and anchor happened not to fail in a small sample.\"" in text
        assert "INCONCLUSIVE is the required classification when bounded evidence cannot distinguish a rare candidate regression from low-rate pre-existing nondeterminism." in text
        assert "must not alter production source solely because an isolated candidate sample contains a failure while a small anchor sample happens to contain none" in text


# The duration-weighted shards, their caches and the exactly-once inventory.
INVENTORY_PATH = QUALIFICATION / "shard_inventory.py"
_inventory_spec = importlib.util.spec_from_file_location("shard_inventory", INVENTORY_PATH)
inventory = importlib.util.module_from_spec(_inventory_spec)
_inventory_spec.loader.exec_module(inventory)


def _executed(root: Path, layer: str, shard: str, cases: list[tuple[str, str]], *, attempt: int = 1,
              skipped: tuple = (), finished: bool = True, index: int = 0) -> None:
    directory = root / f"pytest-executed-{CANDIDATE}-{layer}-{index}-attempt-{attempt}"
    directory.mkdir(parents=True)
    (directory / "shard.txt").write_text(f"{layer} {shard} {layer}-{index}\n", encoding="utf-8")
    if finished:
        body = "".join(f'<testcase classname="{c}" name="{n}">{"<skipped/>" if (c, n) in skipped else ""}</testcase>'
                       for c, n in cases)
        (directory / "results.xml").write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8")


def test_the_pytest_inventory_proves_every_test_ran_exactly_once_in_its_own_shard(tmp_path) -> None:
    nodes = {"tests/test_a.py::test_one": 1, "tests/test_a.py::TestK::test_two[x-1]": 2, "tests/test_b.py::test_three": 2}
    manifest = {"contract": {"shards": 2, "nodes": nodes}}
    case = inventory.node_case
    assert case("tests/test_a.py::TestK::test_two[x-1]") == ("tests.test_a.TestK", "test_two[x-1]")
    # pytest splits only the part before the first "[": a parameter may hold "::".
    assert case("tests/test_a.py::test_host[::1]") == ("tests.test_a", "test_host[::1]")
    assert case("tests/test_a.py::TestK::test_url[http://[::1]/f]") == ("tests.test_a.TestK", "test_url[http://[::1]/f]")
    good = tmp_path / "good"
    _executed(good, "contract", "1/2", [case("tests/test_a.py::test_one")], index=0)
    _executed(good, "contract", "2/2", [case("tests/test_a.py::TestK::test_two[x-1]"), case("tests/test_b.py::test_three")],
              index=1)
    assert inventory.pytest_verify(manifest, good) == []
    # A re-run attempt replaces that shard's evidence; earlier attempts are ignored.
    _executed(good, "contract", "1/2", [], attempt=2, index=0)
    assert any("never ran tests.test_a::test_one" in p for p in inventory.pytest_verify(manifest, good))
    for build, expected in (
        (lambda root: _executed(root, "contract", "1/2", [case("tests/test_a.py::test_one")]), "no evidence from shard(s) [2]"),
        (lambda root: (_executed(root, "contract", "1/2", [case("tests/test_a.py::test_one")], index=0),
                       _executed(root, "contract", "2/2", [case("tests/test_a.py::test_one"),
                                                           case("tests/test_a.py::TestK::test_two[x-1]"),
                                                           case("tests/test_b.py::test_three")], index=1)),
         "ran 2 times tests.test_a::test_one"),
        (lambda root: (_executed(root, "contract", "1/2", [case("tests/test_a.py::test_one")], index=0),
                       _executed(root, "contract", "2/2", [], finished=False, index=1)),
         "contract shard 2: no results.xml"),
        (lambda root: (_executed(root, "contract", "1/2", [case("tests/test_a.py::test_one")], index=0,
                                 skipped=(case("tests/test_a.py::test_one"),)),
                       _executed(root, "contract", "2/2", [case("tests/test_a.py::TestK::test_two[x-1]"),
                                                           case("tests/test_b.py::test_three")], index=1)),
         "skipped tests.test_a::test_one"),
        (lambda root: (_executed(root, "contract", "1/2", [case("tests/test_a.py::test_one"), ("tests.test_c", "test_new")],
                                 index=0),
                       _executed(root, "contract", "2/2", [case("tests/test_a.py::TestK::test_two[x-1]"),
                                                           case("tests/test_b.py::test_three")], index=1)),
         "uninventoried test tests.test_c::test_new"),
        (lambda root: (_executed(root, "contract", "1/2", [case("tests/test_b.py::test_three")], index=0),
                       _executed(root, "contract", "2/2", [case("tests/test_a.py::test_one"),
                                                           case("tests/test_a.py::TestK::test_two[x-1]")], index=1)),
         "ran in shard 1, owned by shard 2"),
    ):
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        root.mkdir()
        build(root)
        problems = inventory.pytest_verify(manifest, root)
        assert any(expected in problem for problem in problems), (expected, problems)


def test_the_pytest_manifest_uses_the_one_partition_owner(tmp_path) -> None:
    from conftest import shard_of
    collected = tmp_path / "contract.txt"
    collected.write_text("tests/test_v113_identity_anchor.py::test_transfer_595_continues_after_debrid_link_with_every_member\n"
                         "tests/test_a.py::test_one\n\n3 tests collected\n", encoding="utf-8")
    runtime = tmp_path / "runtime.txt"
    runtime.write_text("tests/test_r.py::test_real\n", encoding="utf-8")
    manifest = inventory.pytest_manifest(ROOT / "backend", {"contract": collected, "runtime": runtime},
                                         {"contract": 2, "runtime": 1})
    assert manifest["contract"]["shards"] == 2 and manifest["runtime"]["shards"] == 1
    for layer, data in manifest.items():
        assert all(owner == shard_of(node, data["shards"], layer) for node, owner in data["nodes"].items())
    assert manifest["contract"]["nodes"] == {
        "tests/test_v113_identity_anchor.py::test_transfer_595_continues_after_debrid_link_with_every_member": 1,
        "tests/test_a.py::test_one": 2}
    # A shard that would own nothing -- the isolated test no longer collected, say -- is refused.
    stale = tmp_path / "stale.txt"
    stale.write_text("tests/test_a.py::test_one\n", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"shard\(s\) \[1\] own no collected test"):
        inventory.pytest_manifest(ROOT / "backend", {"contract": stale, "runtime": runtime}, {"contract": 2, "runtime": 1})


def test_every_browser_spec_file_belongs_to_exactly_one_shard_whole() -> None:
    spec_dir = ROOT / "frontend" / "browser"
    files = sorted(path.name for path in spec_dir.glob("*.spec.js"))
    table = json.loads((QUALIFICATION / "browser_spec_seconds.json").read_text(encoding="utf-8"))["seconds"]
    for shards in (1, 3, 6):
        plan = inventory.browser_plan(spec_dir, shards)
        assert sorted(plan) == files and set(plan.values()) == set(range(1, shards + 1))
    plan = inventory.browser_plan(spec_dir, 6)
    load = {}
    for name, owner in plan.items():
        load[owner] = load.get(owner, 0.0) + table.get(name, 0.0)
    assert max(load.values()) - min(load.values()) <= max(table.values())
    # The plan is a pure function of the spec files and the committed table.
    assert plan == inventory.browser_plan(spec_dir, 6)
    # Each name is passed to Playwright as a file filter (a pattern over the path):
    # none may also select another spec file.
    for name in files:
        assert [other for other in files if re.search(name, other)] == [name], name


def test_the_browser_inventory_matches_listing_and_results(tmp_path) -> None:
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    for name in ("a.spec.js", "b.spec.js"):
        (spec_dir / name).write_text("", encoding="utf-8")
    plan = inventory.browser_plan(spec_dir, 2)
    listing = tmp_path / "full-list.txt"
    listing.write_text("Listing tests:\n  a.spec.js:3:1 › one\n  a.spec.js:9:3 › group › two\n"
                       "  b.spec.js:5:1 › three\nTotal: 3 tests in 2 files\n", encoding="utf-8")

    def shard_results(root, shard, specs):
        directory = root / f"browser-executed-{CANDIDATE}-shard-{shard - 1}-attempt-1"
        directory.mkdir(parents=True)
        (directory / "shard.txt").write_text(f"{shard}/2\n", encoding="utf-8")
        suites = [{"title": file, "file": file, "specs": [s for s in top], "suites": nested}
                  for file, top, nested in specs]
        (directory / "results.json").write_text(json.dumps({"suites": suites}), encoding="utf-8")

    a = ("a.spec.js", [{"title": "one", "file": "a.spec.js", "line": 3, "column": 1, "tests": [{"status": "expected"}]}],
         [{"title": "group", "file": "a.spec.js", "specs": [
             {"title": "two", "file": "a.spec.js", "line": 9, "column": 3, "tests": [{"status": "expected"}]}], "suites": []}])
    b = ("b.spec.js", [{"title": "three", "file": "b.spec.js", "line": 5, "column": 1, "tests": [{"status": "unexpected"}]}], [])
    good = tmp_path / "good"
    shard_results(good, plan["a.spec.js"], [a])
    shard_results(good, plan["b.spec.js"], [b])
    assert inventory.browser_verify(listing, good, 2, spec_dir) == []
    bad = tmp_path / "bad"
    shard_results(bad, plan["a.spec.js"], [a])
    problems = inventory.browser_verify(listing, bad, 2, spec_dir)
    assert any("no evidence from shard(s)" in problem for problem in problems)
    assert inventory.browser_listed("  [chromium] › a.spec.js:3:1 › one\n") == [("a.spec.js:3:1", "one")]


def test_the_runtime_and_browser_provisioning_caches_are_keyed_by_what_they_build() -> None:
    steps = {step["name"]: step for step in _steps(TESTS_WORKFLOW)}
    inputs = steps["Resolve the supported runtime's build inputs (runtime layer)"]
    assert "--print-uris aria2" in inputs["run"] and "os_release=" in inputs["run"]
    aria2 = steps["Restore the built aria2 packages (runtime layer)"]["with"]
    assert "steps.runtime_inputs.outputs.aria2_source" in aria2["key"] and "hashFiles('packaging/aria2/**')" in aria2["key"]
    assert "steps.runtime_inputs.outputs.os_release" in aria2["key"]
    rsync = steps["Restore the built rsync (runtime layer)"]["with"]
    for part in ("env.RSYNC_VERSION", "env.RSYNC_SHA256", "hashFiles('.github/workflows/tests.yml')", "os_release"):
        assert part in rsync["key"], part
    provide = steps["Provide the supported runtime (runtime layer)"]
    assert 'if [ "$ARIA2_CACHED" != true ]; then' in provide["run"] and 'if [ "$RSYNC_CACHED" != true ]; then' in provide["run"]
    # A hit is held to the same prerequisite assertions as a fresh build.
    # Only what the prerequisite assertions verified is ever saved.
    names = list(steps)
    for name in ("Save the built aria2 packages (runtime layer)", "Save the built rsync (runtime layer)"):
        assert names.index("Assert the runtime layer prerequisites") < names.index(name)
    for name in ("Save the built aria2 packages (runtime layer)", "Save the built rsync (runtime layer)"):
        assert "cache-hit != 'true'" in steps[name]["if"] and "cache-primary-key" in steps[name]["with"]["key"]
    browser = {step["name"]: step for step in _steps(BROWSER_WORKFLOW)}
    cache = browser["Restore the locked Playwright Chromium and its system packages"]["with"]
    assert "hashFiles('frontend/browser/package-lock.json')" in cache["key"] and "steps.runner_os.outputs.release" in cache["key"]
    install = browser["Install and audit locked Playwright Chromium"]["run"]
    assert "npx playwright install --with-deps chromium" in install and "/var/cache/apt/archives/" in install
    # The fonts the specs measure are pinned: exact upstream builds by SHA-256, made the defaults, checked.
    fonts = browser["Pin the fonts the browser specs measure"]["run"]
    assert fonts == 'bash .github/qualification/install_browser_fonts.sh "$HOME/.cache/dp-browser-fonts"'
    assert "install_browser_fonts.sh" in browser["Restore the pinned browser fonts"]["with"]["key"]
    assert list(browser).index("Pin the fonts the browser specs measure") < list(browser).index(
        "Inventory and run browser runtime contract")
    script = (ROOT / ".github" / "qualification" / "install_browser_fonts.sh").read_text(encoding="utf-8")
    assert script.count("https://github.com/notofonts/") == 5 and "sha256sum -c --quiet" in script
    assert 'if [ "$file" != "$target/$expected" ]; then' in script
    assert "cache-hit != 'true'" in browser["Save the locked Playwright Chromium and its system packages"]["if"]
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        for uses in re.findall(r"uses:\s*(\S+)", path.read_text(encoding="utf-8")):
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", uses), uses   # every action pinned to a commit


def test_the_inventory_jobs_judge_every_shard_and_security_runs_on_its_own() -> None:
    jobs = _workflow(TESTS_WORKFLOW)["jobs"]
    # Skipped only with the matrix itself: in a narrowed hotfix run (hotfix lane).
    assert jobs["inventory"]["needs"] == "test"
    assert jobs["inventory"]["if"] == "${{ !cancelled() && needs.test.result != 'skipped' }}"
    verify = "\n".join(step.get("run", "") for step in jobs["inventory"]["steps"])
    assert "shard_inventory.py pytest-verify" in verify and 'exit "${PIPESTATUS[0]}"' in verify
    assert "needs" not in jobs["security"]
    steps = {step["name"]: step for step in _steps(TESTS_WORKFLOW)}
    assert steps["Inventory every test and the shard that owns it"]["if"] == "matrix.static"
    executed = steps["Upload the tests this shard ran"]
    assert executed["if"] == "always()" and "attempt-${{ github.run_attempt }}" in executed["with"]["name"]
    # An explicitly named node id is never shard-filtered, in the candidate tree or the anchor's.
    assert 'timeout "$run_timeout" env -u DP_TEST_SHARD "$py" -m pytest "$nodeid"' in _runs(TESTS_WORKFLOW)
    browser = _workflow(BROWSER_WORKFLOW)["jobs"]["inventory"]
    assert "shard_inventory.py browser-verify" in "\n".join(step.get("run", "") for step in browser["steps"])


# "Re-run failed jobs": the inventory judges each shard's latest attempt, from a
# listing that includes every attempt. The download is emulated exactly as the
# pinned actions/download-artifact v8.0.2 performs it with github-token + run-id:
# the REST listing of the run, the newest artifact per name, the glob pattern,
# and one directory per artifact unless exactly one matched.
def _download(artifacts: list[tuple[int, str, dict[str, str]]], pattern: str, root: Path) -> None:
    import fnmatch
    newest: dict[str, tuple[int, dict]] = {}
    for artifact_id, name, files in sorted(artifacts, key=lambda artifact: -artifact[0]):
        newest.setdefault(name, (artifact_id, files))
    chosen = [(name, files) for name, (_id, files) in sorted(newest.items()) if fnmatch.fnmatchcase(name, pattern)]
    root.mkdir(parents=True, exist_ok=True)
    for name, files in chosen:
        target = root if len(chosen) == 1 else root / name
        target.mkdir(parents=True, exist_ok=True)
        for file_name, content in files.items():
            (target / file_name).write_text(content, encoding="utf-8")


def _shard_evidence(layer: str, shard: str, index: int, nodes: list[str] | None) -> dict[str, str]:
    files = {"shard.txt": f"{layer} {shard} {layer}-{index}\n"}
    if nodes is not None:
        body = "".join(f'<testcase classname="{c}" name="{n}"></testcase>' for c, n in map(inventory.node_case, nodes))
        files["results.xml"] = f"<testsuites><testsuite>{body}</testsuite></testsuites>"
    return files


def test_a_partial_rerun_is_judged_from_each_shard_s_latest_attempt_and_fails_closed(tmp_path) -> None:
    owners = {"tests/test_a.py::test_one": 1, "tests/test_b.py::test_two": 2, "tests/test_c.py::test_three[::1]": 3}
    manifest = {"contract": {"shards": 3, "nodes": owners}}
    by_shard = {shard: [node for node, owner in owners.items() if owner == shard] for shard in (1, 2, 3)}
    name = lambda index, attempt: f"pytest-executed-{CANDIDATE}-contract-{index}-attempt-{attempt}"
    first = [(10 + index, name(index, 1), _shard_evidence("contract", f"{index + 1}/3", index, by_shard[index + 1]))
             for index in range(3)]
    # Attempt 1's shard 2 evidence is stale and wrong (it also claims shard 3's test):
    # judged, it would fail; the partial rerun replaces it.
    first[1] = (11, name(1, 1), _shard_evidence("contract", "2/3", 1, by_shard[2] + by_shard[3]))
    scenarios = {
        "partial rerun of shard 2": (first + [(20, name(1, 2), _shard_evidence("contract", "2/3", 1, by_shard[2]))], []),
        "rerun shard 2 never finished": (first + [(20, name(1, 2), _shard_evidence("contract", "2/3", 1, None))],
                                         ["contract shard 2: no results.xml"]),
        "rerun shard 2 ran another shard's test": (
            first + [(20, name(1, 2), _shard_evidence("contract", "2/3", 1, by_shard[2] + by_shard[3]))],
            ["ran 2 times tests.test_c::test_three[::1]"]),
        # A listing limited to the current attempt would hold only the rerun shard.
        "earlier attempts not listed": ([(20, name(1, 2), _shard_evidence("contract", "2/3", 1, by_shard[2]))],
                                        ["no evidence from shard(s)"]),
        "one shard's artifact alone": ([(10, name(0, 1), _shard_evidence("contract", "1/3", 0, by_shard[1]))],
                                       ["no evidence from shard(s) [1, 2, 3]"]),
    }
    for label, (artifacts, expected) in scenarios.items():
        root = tmp_path / label.replace(" ", "-").replace("'", "")
        _download(artifacts, f"pytest-executed-{CANDIDATE}-*", root)
        problems = inventory.pytest_verify(manifest, root)
        if not expected:
            assert problems == [], (label, problems)
        for text in expected:
            assert any(text in problem for problem in problems), (label, problems)


def test_a_partial_browser_rerun_is_judged_from_each_shard_s_latest_attempt(tmp_path) -> None:
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    for spec in ("a.spec.js", "b.spec.js"):
        (spec_dir / spec).write_text("", encoding="utf-8")
    plan = inventory.browser_plan(spec_dir, 2)
    listing = "  a.spec.js:3:1 › one\n  b.spec.js:5:1 › two\nTotal: 2 tests in 2 files\n"
    cases = {"a.spec.js": ("one", 3), "b.spec.js": ("two", 5)}

    def evidence(shard: int, status: str | None) -> dict[str, str]:
        files = {"shard.txt": f"{shard}/2\n", "full-list.txt": listing}
        if status is not None:
            spec = next(name for name, owner in plan.items() if owner == shard)
            title, line = cases[spec]
            files["results.json"] = json.dumps({"suites": [{"title": spec, "file": spec, "suites": [], "specs": [
                {"title": title, "file": spec, "line": line, "column": 1, "tests": [{"status": status}]}]}]})
        return files

    name = lambda shard, attempt: f"browser-executed-{CANDIDATE}-shard-{shard - 1}-attempt-{attempt}"
    first = [(10, name(1, 1), evidence(1, "expected")), (11, name(2, 1), evidence(2, "skipped"))]
    for label, artifacts, ok in (
        ("rerun replaces a stale attempt", first + [(20, name(2, 2), evidence(2, "expected"))], True),
        ("rerun never finished", first + [(20, name(2, 2), evidence(2, None))], False),
        ("earlier attempts not listed", [(20, name(2, 2), evidence(2, "expected"))], False),
    ):
        root = tmp_path / label.replace(" ", "-")
        _download(artifacts, f"browser-executed-{CANDIDATE}-*", root)
        listed = next(root.rglob("full-list.txt"))
        assert (inventory.browser_verify(listed, root, 2, spec_dir) == []) is ok, label


def test_every_attempt_records_its_shard_first_and_its_evidence_is_required() -> None:
    for path, name in ((TESTS_WORKFLOW, "Upload the tests this shard ran"), (BROWSER_WORKFLOW, "Upload the cases this shard ran")):
        steps = _steps(path)
        names = [step["name"] for step in steps]
        assert names.index("Record this shard's identity") == 0, path.name  # before Checkout, which can fail
        upload = steps[names.index(name)]
        assert upload["if"] == "always()" and upload["with"]["if-no-files-found"] == "error", path.name
        assert "shard.txt" in steps[names.index("Record this shard's identity")]["run"]


def test_every_attempt_s_inventory_manifest_must_agree(tmp_path) -> None:
    one = {"contract": {"shards": 1, "nodes": {"tests/test_a.py::test_one": 1}}}
    text = json.dumps(one, indent=0, sort_keys=True)
    for layout in (("manifest.json",), ("a-attempt-1/manifest.json", "a-attempt-2/manifest.json")):
        root = tmp_path / str(len(layout))
        for relative in layout:
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(text, encoding="utf-8")
        assert inventory.read_manifest(root) == one
    (tmp_path / "2" / "a-attempt-2" / "manifest.json").write_text(text.replace('"shards": 1', '"shards": 2'),
                                                                    encoding="utf-8")
    with pytest.raises(ValueError, match="disagree"):
        inventory.read_manifest(tmp_path / "2")
    with pytest.raises(OSError):
        inventory.read_manifest(tmp_path / "empty")
    (tmp_path / "empty").mkdir()
    with pytest.raises(OSError):
        inventory.read_manifest(tmp_path / "empty")
    steps = _workflow(TESTS_WORKFLOW)["jobs"]["inventory"]["steps"]
    download = next(step for step in steps if step["name"] == "Download the test inventory")
    assert "merge-multiple" not in download["with"]
    assert '--manifest "$RUNNER_TEMP/inventory"' in "\n".join(step.get("run", "") for step in steps)


def test_the_inventory_jobs_list_every_attempt_s_artifacts() -> None:
    for path in (TESTS_WORKFLOW, BROWSER_WORKFLOW):
        job = _workflow(path)["jobs"]["inventory"]
        assert job["permissions"] == {"contents": "read", "actions": "read"}, path.name
        downloads = [step for step in job["steps"] if "download-artifact" in step.get("uses", "")]
        assert downloads, path.name
        for step in downloads:
            assert step["with"]["github-token"] == "${{ github.token }}", (path.name, step["name"])
            assert step["with"]["run-id"] == "${{ github.run_id }}", (path.name, step["name"])


def test_a_test_for_one_operating_system_runs_on_it_and_is_never_a_skip_elsewhere() -> None:
    """``only_on`` deselects a test where its system is not (never a skip, so a
    skip still fails every layer); the installers' build runs the desktop
    modules on Windows, macOS and Linux. Three modules are not run there: the
    two media runtime modules need the executors' runtime layer, which that
    build does not provide, and the process-ownership portability module's one
    Windows case needs the gate's own process; on their other systems those
    cases run in no workflow (as when they were skipped), named here so that
    adding another is a decision."""
    conftest = (ROOT / "backend" / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "config.hook.pytest_deselected(items=elsewhere)" in conftest
    desktop = (ROOT / ".github" / "workflows" / "desktop-artifacts.yml").read_text(encoding="utf-8")
    run = " ".join(line for line in desktop.splitlines() if '"$PY" -B -m pytest ' in line)
    elsewhere = {"test_v114_media_native_confinement.py", "test_v113_media_downloads_runtime.py",
                 "test_v114_process_ownership_portability.py"}
    for path in sorted((ROOT / "backend" / "tests").glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        source = path.read_text(encoding="utf-8")
        assert "pytest.mark.skipif(os.name" not in source and "pytest.mark.skipif(sys.platform" not in source, path.name
        if "pytest.mark.only_on(" in source and path.name not in elsewhere:
            assert f"tests/{path.name}" in run, path.name


def test_the_deletion_of_downloaded_files_runs_on_every_system_the_installers_are_for() -> None:
    """Tests runs on Linux only. Every module with a ``native_deletion`` test is
    named by the installers' build, which runs it once on each system: not
    conditional, not allowed to fail, and never green over a skip."""
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "desktop-artifacts.yml").read_text(encoding="utf-8"))["jobs"]
    found = [step for job in steps.values() for step in job["steps"] if "-m native_deletion" in step.get("run", "")]
    # One step, in the one list the three platforms' builds share.
    assert len(found) == 3 and found[0] == found[1] == found[2] and not {"if", "continue-on-error"} & set(found[0]), found
    run = found[0]["run"]
    assert run.count("-m pytest") == 1 and "get('skipped')" in run and "||" not in run
    marked = {path.name for path in (ROOT / "backend" / "tests").glob("test_*.py")
              if "pytest.mark.native_deletion" in path.read_text(encoding="utf-8") and path.name != Path(__file__).name}
    assert marked and marked == set(re.findall(r"tests/(test_\w+\.py)", run))
