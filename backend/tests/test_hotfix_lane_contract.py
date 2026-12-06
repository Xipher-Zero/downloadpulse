"""The reduced hotfix lane (docs/RELEASE_PROCESS.md, "Reduced hotfix lane").

One explicit switch -- a ``workflow_dispatch`` with ``hotfix: true`` -- selects
it, in each workflow that has one; nothing infers it. In hotfix mode:

* Tests runs only the tests ``.github/qualification/hotfix_test_selection.py``
  selects (or, when that selects the full suite, the unchanged matrix);
* Image publishes the amd64-only write-once ``sha-<sha>-amd64``;
* Container Security and Candidate Runtime Qualification qualify that amd64
  candidate alone and say so in their predicates (``scope: hotfix-amd64``);
* Release Promotion moves a version tag (never ``latest``) to it, requiring for
  the exact SHA: Tests, CodeQL, Image, Container Security, Candidate Runtime
  Qualification (and Browser Runtime under the existing interface rule).

Every path without ``hotfix`` behaves exactly as before; the original checks
below are run against the real step scripts, with a stand-in ``gh``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SELECTION_PATH = ROOT / ".github" / "qualification" / "hotfix_test_selection.py"
WAITER_PATH = ROOT / ".github" / "qualification" / "candidate_image.py"

SHA = "0123456789abcdef0123456789abcdef01234567"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


hs = _load("hotfix_test_selection", SELECTION_PATH)
waiter = _load("candidate_image_hotfix", WAITER_PATH)


def _yaml(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _on(name: str) -> dict:
    workflow = _yaml(name)
    return workflow.get("on", workflow.get(True))


def _step(name: str, job: str, step: str) -> dict:
    return next(s for s in _yaml(name)["jobs"][job]["steps"] if s.get("name") == step)


# -- The one switch ---------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["tests.yml", "image.yml", "container-security.yml",
                                  "candidate-runtime-qualification.yml", "release-promotion.yml"])
def test_the_lane_is_only_an_explicit_boolean_dispatch_input_defaulting_to_false(name):
    on = _on(name)
    hotfix = on["workflow_dispatch"]["inputs"]["hotfix"]
    assert hotfix["type"] == "boolean" and hotfix["default"] is False and hotfix["required"] is False
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    # read only through the dispatch input, never from a version, branch name or ref
    assert "inputs.hotfix" in text
    for inferred in ("contains(github.ref, 'hotfix')", "hotfix/", "github.head_ref"):
        assert inferred not in text, (name, inferred)


def test_no_workflow_runs_on_a_push_of_an_unlisted_branch():
    # Pushing a review branch (such as hotfix-lane) starts nothing: every push
    # trigger names its branches, and none is a catch-all.
    for path in WORKFLOWS.glob("*.yml"):
        push = (_on(path.name) or {}).get("push")
        if push is None:
            continue
        branches = push.get("branches") or []
        assert "**" not in branches and "*" not in branches, path.name
        assert "hotfix-lane" not in branches, path.name


# -- Tests: the narrowed run ------------------------------------------------------------------------

def test_tests_narrows_only_in_its_own_jobs_and_keeps_the_matrix_for_everything_else():
    jobs = _yaml("tests.yml")["jobs"]
    assert list(jobs)[0] == "test"            # the matrix stays the workflow's first job
    assert jobs["hotfix-select"]["if"] == "github.event_name == 'workflow_dispatch' && inputs.hotfix"
    # The matrix runs unless the selection said narrow (skipped selection: every other event).
    assert jobs["test"]["needs"] == "hotfix-select"
    assert jobs["test"]["if"] == "${{ !cancelled() && needs.hotfix-select.outputs.mode != 'narrow' }}"
    assert jobs["inventory"]["if"] == "${{ !cancelled() && needs.test.result != 'skipped' }}"
    assert "needs" not in jobs["security"] and "if" not in jobs["security"]
    assert jobs["hotfix-tests"]["needs"] == "hotfix-select"
    assert jobs["hotfix-tests"]["if"] == "needs.hotfix-select.outputs.mode == 'narrow'"
    select = _step("tests.yml", "hotfix-select", "Select the hotfix tests")["run"]
    assert '.github/qualification/hotfix_test_selection.py --candidate "$GITHUB_SHA"' in select
    checkout = _step("tests.yml", "hotfix-select", "Checkout the candidate and its tags")["with"]
    assert checkout["fetch-depth"] == 0 and checkout["fetch-tags"] is True


def test_the_narrowed_run_is_one_sharded_contract_layer_invocation_that_blocks_on_any_failure_or_skip():
    jobs = _yaml("tests.yml")["jobs"]
    job = jobs["hotfix-tests"]
    runs = [step.get("run", "") for step in job["steps"]]
    invocations = [line for run in runs for line in run.splitlines()
                   if "-m pytest" in line and "--collect-only" not in line]
    assert len(invocations) == 1
    assert invocations[0].strip().startswith('python -m pytest $HOTFIX_TESTS -m "not real_runtime"')
    selection = "${{ needs.hotfix-select.outputs.tests }}"
    assert job["env"]["HOTFIX_TESTS"] == selection
    # Four runners, balanced over the selection alone (tests/conftest.py DP_TEST_SHARD_SCOPE).
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3, 4] and job["strategy"]["fail-fast"] is False
    assert job["env"]["DP_TEST_SHARD"] == "${{ matrix.shard }}/4" and job["env"]["HOTFIX_SHARDS"] == 4
    assert job["env"]["DP_TEST_SHARD_SCOPE"] == selection
    text = yaml.safe_dump(job) + yaml.safe_dump(jobs["hotfix-inventory"])
    for forbidden in ("continue-on-error", "--reruns", "gh run rerun", "gh workflow run", "|| true"):
        assert forbidden not in text, forbidden
    skip = next(step for step in job["steps"] if step["name"] == "No hotfix test skipped")
    assert skip["if"] == "always()" and "sys.exit(1 if skipped else 0)" in skip["run"]
    # Each selected test ran exactly once, in the shard owning it (an empty or missing shard fails).
    inventory = jobs["hotfix-inventory"]
    assert inventory["needs"] == "hotfix-tests"
    assert inventory["if"] == "${{ !cancelled() && needs.hotfix-tests.result != 'skipped' }}"
    verify = next(step for step in inventory["steps"] if step["name"] == "Every selected test ran exactly once")
    assert "shard_inventory.py pytest-verify" in verify["run"] and 'exit "${PIPESTATUS[0]}"' in verify["run"]
    manifest = next(step for step in job["steps"] if step["name"] == "Inventory the selected tests (hotfix)")
    assert manifest["if"] == "matrix.shard == 1" and '--contract-shards "$HOTFIX_SHARDS"' in manifest["run"]
    assert "--runtime" not in manifest["run"]


def test_a_scoped_shard_plan_balances_the_selection_alone(monkeypatch):
    import conftest
    table = json.loads(conftest.SHARD_TIMINGS.read_text(encoding="utf-8"))["contract"]
    files = sorted({node.split("::")[0] for node in table})[:40]
    monkeypatch.setenv("DP_TEST_SHARD_SCOPE", " ".join(files))
    scope = conftest._scope()
    assert scope == frozenset(files)
    owners = {node: conftest.shard_of(node, 4, "contract", scope) for node in table if node.split("::")[0] in files}
    load = dict.fromkeys(range(1, 5), 0.0)
    for node, shard in owners.items():
        load[shard] += table[node]
    # No shard is reserved for an isolated test, and the busiest is within the longest test of the others.
    assert set(load) == set(owners.values()) or len(owners) < 4
    assert max(load.values()) - min(load.values()) <= max(table[node] for node in owners)
    # Without a scope (any caller but collection and the manifest), the full suite's plan.
    assert all(conftest.shard_of(node, 4) == conftest.shard_of(node, 4, "contract", None) for node in owners)
    monkeypatch.delenv("DP_TEST_SHARD_SCOPE")
    assert conftest._scope() is None


# -- The selection ----------------------------------------------------------------------------------

def _tree() -> dict[str, str]:
    """The backend Python files of this checkout (the selection's own input shape)."""
    files = {}
    for path in (ROOT / "backend").rglob("*.py"):
        relative = path.relative_to(ROOT).as_posix()
        if "__pycache__" not in relative:
            files[relative] = path.read_text(encoding="utf-8", errors="replace")
    return files


TREE = _tree()


# A small tree for the decisions that do not need the real one (the real one
# is read once above, for the realistic case).
SMALL = {
    "backend/pkg/__init__.py": "",
    "backend/pkg/leaf.py": "X = 1\n",
    "backend/tests/test_leaf.py": "from pkg import leaf\n",
    **{core: "" for core in hs.CORE},
    **{f"backend/tests/test_filler_{i}.py": "" for i in range(60)},
}


def _select(changes, files=None, base="v1.0.10"):
    return hs.select(changes, TREE if files is None else files, base=base, candidate=SHA)


@pytest.mark.parametrize("path", [
    "backend/requirements.txt", "backend/requirements-dev.in", "Dockerfile", ".dockerignore",
    "backend/main.py", "backend/db/migrations/v112.py", "backend/db/database.py", "backend/core/config.py",
    "backend/tests/conftest.py", "packaging/aria2/build-package.sh", ".github/qualification/known_flakes.json",
    ".github/qualification/hotfix_test_selection.py", ".github/workflows/tests.yml",
])
def test_anything_shared_or_infrastructural_runs_the_full_suite(path):
    selection = _select([("M", "backend/pkg/leaf.py"), ("M", path)], SMALL)
    assert selection.mode == "full" and selection.tests == []
    assert any(reason.startswith(path) and "full suite" in reason for reason in selection.reasons)


def test_no_previous_release_tag_runs_the_full_suite():
    assert _select([("M", "backend/pkg/leaf.py")], SMALL, base=None).mode == "full"


def test_a_path_that_selects_no_test_runs_the_full_suite():
    # (spelled in pieces: this file must not name it)
    unnamed = "docs/internal/" + "unnamed-" + "fixture.md"
    selection = _select([("M", unnamed)], SMALL)
    assert selection.mode == "full"
    assert "no test names this file" in selection.reasons[0]


def test_a_module_change_selects_its_importers_tests_plus_the_core_and_the_tree_scanners():
    selection = _select([("M", "backend/executors/sabnzbd/executor.py")])
    assert selection.mode == "narrow"
    assert set(hs.CORE) <= set(selection.tests)
    # a test importing the module directly, and one reaching it through an importer
    direct = [t for t, text in TREE.items() if t.startswith("backend/tests/test_")
              and "from executors.sabnzbd" + ".executor import" in text]
    assert direct and set(direct) <= set(selection.tests)
    scanners = {t for t, text in TREE.items() if t.startswith("backend/tests/test_") and "rglob(" in text}
    assert scanners <= set(selection.tests)
    # narrower than the suite (the point of the lane), and only existing test files
    all_tests = [t for t in TREE if t.startswith("backend/tests/test_")]
    assert len(selection.tests) <= hs.MAX_SHARE * len(all_tests)
    assert all(t in TREE for t in selection.tests)


def test_the_import_walk_stops_at_the_wiring_hubs():
    files = {
        "backend/pkg/__init__.py": "",
        "backend/pkg/leaf.py": "X = 1\n",
        "backend/pkg/user.py": "from pkg.leaf import X\n",
        "backend/application/composition.py": "import pkg.user\n",
        "backend/pkg/beyond.py": "import application.composition\n",
        "backend/tests/test_leaf.py": "from pkg import leaf\n",
        "backend/tests/test_user.py": "import pkg.user\n",
        "backend/tests/test_beyond.py": "import pkg.beyond\n",
        "backend/tests/test_strings.py": "monkeypatch.setattr('pkg.leaf.X', 2)\n",
        "backend/tests/test_other.py": "import os\n",
        **{core: "" for core in hs.CORE},
        **{f"backend/tests/test_filler_{i}.py": "" for i in range(60)},
    }
    selection = _select([("M", "backend/pkg/leaf.py")], files)
    assert selection.mode == "narrow"
    picked = set(selection.tests) - set(hs.CORE)
    assert picked == {"backend/tests/test_leaf.py", "backend/tests/test_user.py", "backend/tests/test_strings.py"}


def test_test_files_and_helpers_select_themselves_and_their_users_and_a_deleted_test_selects_nothing():
    files = {
        "backend/tests/fake_thing.py": "",
        "backend/tests/test_a.py": "from fake_thing import Fake\n",
        "backend/tests/test_b.py": "",
        **{core: "" for core in hs.CORE},
        **{f"backend/tests/test_filler_{i}.py": "" for i in range(60)},
    }
    selection = _select([("M", "backend/tests/test_b.py"), ("M", "backend/tests/fake_thing.py"),
                         ("D", "backend/tests/test_gone.py")], files)
    assert selection.mode == "narrow"
    assert set(selection.tests) - set(hs.CORE) == {"backend/tests/test_a.py", "backend/tests/test_b.py"}
    unused = _select([("M", "backend/tests/fake_unused.py")], {**files, "backend/tests/fake_unused.py": ""})
    assert unused.mode == "full"


def test_a_mapped_real_runtime_test_runs_the_full_suite():
    files = {
        # (spelled in pieces: this file is not a runtime test)
        "backend/tests/test_rt.py": "import pytest\npytestmark = pytest.mark." + "real_runtime\n",
        **{core: "" for core in hs.CORE},
        **{f"backend/tests/test_filler_{i}.py": "" for i in range(60)},
    }
    selection = _select([("M", "backend/tests/test_rt.py")], files)
    assert selection.mode == "full" and "real_runtime" in selection.reasons[-1]


def test_a_selection_over_half_the_suite_runs_the_full_suite():
    files = {**{core: "" for core in hs.CORE}, **{f"backend/tests/test_x{i}.py": "'VERSION'" for i in range(10)}}
    selection = _select([("M", "VERSION")], files)
    assert selection.mode == "full" and "full suite" in selection.reasons[-1]


def test_the_core_set_exists_and_names_the_contracts():
    for path in hs.CORE:
        assert (ROOT / path).is_file(), path
    for contract in ("test_release_promotion_contract.py", "test_supply_chain_contract.py",
                     "test_release_version_surface.py", "test_v114_desktop_artifacts_contract.py",
                     "test_hotfix_lane_contract.py"):
        assert f"backend/tests/{contract}" in hs.CORE


# -- Image, Container Security, Candidate Runtime Qualification --------------------------------------

@pytest.mark.parametrize("name,platform", [
    ("container-security.yml", '{digest: $amd64_digest, vulnerability_gate: "passed"}'),
    ("candidate-runtime-qualification.yml", '{digest: $amd64_digest, runtime: "passed", non_root: "passed"}'),
])
def test_each_qualifier_qualifies_the_amd64_candidate_alone_only_in_hotfix_mode(name, platform):
    workflow = _yaml(name)
    identity = _step(name, "identity", "Wait for and resolve exact published candidate")
    run = identity["run"]
    assert identity["env"]["HOTFIX"] == "${{ (github.event_name == 'workflow_dispatch' && inputs.hotfix) && 'true' || 'false' }}"
    assert 'source_ref="${source_ref}-amd64"' in run and "waiter_args=(--hotfix)" in run
    assert "^refs/heads/1\\.0\\.[0-9]+$" in run
    assert '[ -n "$arm64_digest" ]' in run
    # without hotfix: both children, exactly as before
    assert 'for value in "$amd64_digest" "$arm64_digest"; do' in run and "collapse to the same artifact" in run
    job = next(key for key in workflow["jobs"] if key in ("scan", "runtime"))
    matrix = workflow["jobs"][job]["strategy"]["matrix"]
    assert matrix["arch"] == ["amd64", "arm64"]
    assert matrix["exclude"] == [{"arch": "${{ needs.identity.outputs.hotfix == 'true' && 'arm64' || 'none' }}"}]
    evidence = next(s for s in workflow["jobs"]["evidence"]["steps"] if s["name"].startswith("Write machine-verifiable"))
    assert evidence["env"]["HOTFIX"] == "${{ needs.identity.outputs.hotfix }}"
    hotfix_part, normal_part = evidence["run"].split("  exit 0\nfi\n")
    assert 'scope: "hotfix-amd64"' in hotfix_part and platform in hotfix_part and "linux/arm64" not in hotfix_part
    assert "scope" not in normal_part and '"linux/arm64"' in normal_part


def test_the_waiter_waits_for_the_hotfix_dispatch_only_when_asked():
    runs = [{"path": waiter.IMAGE_WORKFLOW, "head_sha": SHA, "event": "push", "id": 1, "status": "completed"},
            {"path": waiter.IMAGE_WORKFLOW, "head_sha": SHA, "event": "workflow_dispatch", "id": 2, "status": "completed"}]
    assert [r["id"] for r in waiter.publishers(runs, SHA)] == [1]
    assert [r["id"] for r in waiter.publishers(runs, SHA, "workflow_dispatch")] == [2]
    image = "ghcr.io/xipher-zero/downloadpulse"
    assert waiter.main(["--sha", SHA, "--ref", f"{image}:sha-{SHA}-amd64"]) == 1
    assert waiter.main(["--sha", SHA, "--ref", f"{image}:sha-{SHA}", "--hotfix"]) == 1


# -- Release Promotion ------------------------------------------------------------------------------

def _bash(script: str, env: dict, tmp_path: Path) -> subprocess.CompletedProcess:
    output = tmp_path / "output"
    output.write_text("")
    full = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "GITHUB_REPOSITORY": "Xipher-Zero/downloadpulse",
            **env}
    return subprocess.run(["bash", "-c", script], env=full, capture_output=True, text=True, cwd=tmp_path)


def _outputs(tmp_path: Path) -> dict:
    return dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines() if "=" in line)


RESOLVE = _step("release-promotion.yml", "promote", "Resolve candidate and target")["run"]


@pytest.mark.parametrize("event,ref,dispatch,expected", [
    ("push", "refs/heads/main", {}, {"target_tag": "latest", "hotfix": "false", "source_tag": f"sha-{SHA}"}),
    ("push", "refs/tags/v1.0.11", {}, {"target_tag": "v1.0.11", "hotfix": "false", "source_tag": f"sha-{SHA}"}),
    ("workflow_dispatch", "refs/heads/main", {"DISPATCH_TARGET": "latest", "DISPATCH_DRY_RUN": "true"},
     {"target_tag": "latest", "hotfix": "false", "source_tag": f"sha-{SHA}"}),
    ("workflow_dispatch", "refs/heads/main", {"DISPATCH_TARGET": "v1.0.11", "DISPATCH_DRY_RUN": "false",
                                              "DISPATCH_HOTFIX": "false"},
     {"target_tag": "v1.0.11", "hotfix": "false", "source_tag": f"sha-{SHA}"}),
    ("workflow_dispatch", "refs/heads/main", {"DISPATCH_TARGET": "v1.0.11", "DISPATCH_DRY_RUN": "false",
                                              "DISPATCH_HOTFIX": "true"},
     {"target_tag": "v1.0.11", "hotfix": "true", "source_tag": f"sha-{SHA}-amd64"}),
])
def test_promotion_resolves_hotfix_only_from_the_dispatch_input(tmp_path, event, ref, dispatch, expected):
    env = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "GITHUB_SHA": SHA, "GITHUB_REF_NAME": ref.split("/")[-1],
           "DISPATCH_SHA": SHA, **dispatch}
    # a push never sees a dispatch input, even if one were in the environment
    if event == "push":
        env["DISPATCH_HOTFIX"] = "true"
    result = _bash(RESOLVE, env, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = _outputs(tmp_path)
    for key, value in expected.items():
        assert outputs[key] == value, key


@pytest.mark.parametrize("target", ["latest", "sha-abc", "main"])
def test_a_hotfix_never_promotes_latest_or_anything_but_a_version_tag(tmp_path, target):
    env = {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": SHA,
           "DISPATCH_SHA": SHA, "DISPATCH_TARGET": target, "DISPATCH_DRY_RUN": "false", "DISPATCH_HOTFIX": "true"}
    result = _bash(RESOLVE, env, tmp_path)
    assert result.returncode == 1
    assert "source_tag" not in _outputs(tmp_path)


QUALIFY = _step("release-promotion.yml", "promote", "Verify all qualification workflows succeeded for exact SHA")["run"]
FILES = {"Tests": "tests.yml", "Browser Runtime": "browser-runtime.yml", "CodeQL": "codeql.yml",
         "Container Security": "container-security.yml",
         "Candidate Runtime Qualification": "candidate-runtime-qualification.yml", "Image": "image.yml",
         "Desktop Artifacts": "desktop-artifacts.yml", "WS3 Adversarial": "ws3-adversarial.yml"}


def _run(name: str, event: str, branch: str = "1.0.11", conclusion: str = "success") -> dict:
    return {"name": name, "path": f".github/workflows/{FILES[name]}", "event": event, "head_branch": branch,
            "head_sha": SHA, "status": "completed", "conclusion": conclusion}


def _qualify(tmp_path: Path, runs: list[dict], hotfix: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "runs.json").write_text("\n".join(json.dumps(run) for run in runs))
    calls = tmp_path / "calls"
    (bin_dir / "gh").write_text(f"#!/bin/sh\necho \"$@\" >> {calls}\ncat {tmp_path / 'runs.json'}\n")
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    # the polling loop's first and last attempt only: a missing run is judged at once
    (bin_dir / "seq").write_text('#!/bin/sh\necho "$1"\n[ "$2" = "$1" ] || echo "$2"\n')
    for tool in ("gh", "sleep", "seq"):
        (bin_dir / tool).chmod(0o755)
    env = {"GH_TOKEN": "x", "CANDIDATE_SHA": SHA, "HOTFIX": hotfix,
           "QUALIFYING_HEAD_BRANCHES": _yaml("release-promotion.yml")["env"]["QUALIFYING_HEAD_BRANCHES"]}
    # outside a repository git describe finds no tag: Browser Runtime stays required
    return _bash(QUALIFY, env, tmp_path)


ALL_PUSH = [_run(name, "push") for name in ("Tests", "Browser Runtime", "CodeQL", "Container Security",
                                            "Candidate Runtime Qualification", "Image")]
HOTFIX_RUNS = [_run("Tests", "workflow_dispatch"), _run("Browser Runtime", "push"), _run("CodeQL", "push"),
               _run("Container Security", "workflow_dispatch"),
               _run("Candidate Runtime Qualification", "workflow_dispatch"), _run("Image", "workflow_dispatch")]


class TestQualificationGate:
    """The real qualification step, against a stand-in gh (jq, as on every runner)."""

    def test_normal_mode_passes_on_every_push_run_and_queries_push_runs_only(self, tmp_path):
        result = _qualify(tmp_path, ALL_PUSH, "false")
        assert result.returncode == 0, result.stdout
        assert "&event=push&per_page=100" in (tmp_path / "calls").read_text()
        assert "HOTFIX LANE: required" not in result.stdout

    def test_normal_mode_never_counts_a_dispatch_run(self, tmp_path):
        result = _qualify(tmp_path, HOTFIX_RUNS, "false")
        assert result.returncode == 1 and "Timed out" in result.stdout
        for name in ("Tests", "Image", "Container Security", "Candidate Runtime Qualification"):
            assert name in result.stdout.splitlines()[-1]

    def test_hotfix_mode_passes_on_the_hotfix_dispatches_for_the_exact_sha(self, tmp_path):
        result = _qualify(tmp_path, HOTFIX_RUNS, "true")
        assert result.returncode == 0, result.stdout
        assert "event=" not in (tmp_path / "calls").read_text()
        assert result.stdout.count("QUALIFIED (hotfix):") == 6

    def test_hotfix_mode_accepts_the_full_push_run_of_tests(self, tmp_path):
        runs = [_run("Tests", "push")] + HOTFIX_RUNS[1:]
        assert _qualify(tmp_path, runs, "true").returncode == 0

    @pytest.mark.parametrize("dropped", ["Tests", "CodeQL", "Container Security", "Candidate Runtime Qualification",
                                         "Image", "Browser Runtime"])
    def test_hotfix_mode_still_requires_each_gate(self, tmp_path, dropped):
        runs = [run for run in HOTFIX_RUNS if run["name"] != dropped]
        result = _qualify(tmp_path, runs, "true")
        assert result.returncode == 1 and dropped in result.stdout.splitlines()[-1]

    @pytest.mark.parametrize("mutate", [
        {"conclusion": "failure"}, {"head_branch": "hotfix-lane"}, {"head_branch": "feature/x"},
        {"head_sha": "f" * 40}, {"event": "pull_request"},
    ])
    def test_hotfix_mode_keeps_the_exact_sha_branch_and_success_rules(self, tmp_path, mutate):
        runs = [dict(run, **mutate) if run["name"] == "Image" else run for run in HOTFIX_RUNS]
        assert _qualify(tmp_path, runs, "true").returncode == 1

    def test_hotfix_image_must_be_the_dispatch_not_the_multi_architecture_push(self, tmp_path):
        runs = [run for run in HOTFIX_RUNS if run["name"] != "Image"] + [_run("Image", "push")]
        assert _qualify(tmp_path, runs, "true").returncode == 1

    def test_desktop_artifacts_and_ws3_are_never_required(self, tmp_path):
        failing = [_run("Desktop Artifacts", "push", conclusion="failure"),
                   _run("WS3 Adversarial", "push", conclusion="failure")]
        assert _qualify(tmp_path, ALL_PUSH + failing, "false").returncode == 0
        assert _qualify(tmp_path, HOTFIX_RUNS + failing, "true").returncode == 0


def test_promotion_keeps_the_normal_checks_verbatim_and_adds_the_hotfix_ones_beside_them():
    text = (WORKFLOWS / "release-promotion.yml").read_text(encoding="utf-8")
    # normal: both children, both platforms' predicates, exactly as before
    assert 'for value in "$amd64_digest" "$arm64_digest"; do' in text
    assert text.count('$p.platforms["linux/arm64"].digest == $arm64') == 2
    # hotfix: amd64 alone, predicates scoped to it, and only after all signatures verified
    source = _step("release-promotion.yml", "promote", "Verify immutable source manifest and child identities")["run"]
    assert '[ -z "$arm64_digest" ]' in source
    attest = _step("release-promotion.yml", "promote",
                   "Verify signed security and runtime attestations target exact source digest")["run"]
    assert attest.count('$p.scope == "hotfix-amd64"') == 2
    assert attest.count('($p.platforms | keys) == ["linux/amd64"]') == 2
    assert attest.index("verify_signed 'candidate-runtime-qualification") < attest.index('$p.scope == "hotfix-amd64"')
    guard = _step("release-promotion.yml", "promote", "Hotfix never replaces the multi-architecture release")
    assert guard["if"] == "steps.release.outputs.hotfix == 'true'"
    names = [s["name"] for s in _yaml("release-promotion.yml")["jobs"]["promote"]["steps"]]
    assert names.index("Hotfix never replaces the multi-architecture release") < names.index(
        "Promote verified digest to mutable release tag")
    # one promotion step for both modes: the verified digest, never a rebuild
    promote = _step("release-promotion.yml", "promote", "Promote verified digest to mutable release tag")["run"]
    assert 'docker buildx imagetools create --tag "$target_ref" "$source_ref"' in promote
