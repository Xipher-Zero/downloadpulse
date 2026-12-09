"""Qualification failure ledger: offline proofs (docs/internal/QUALIFICATION_DETERMINISM.md section 13).

Every case drives the real collector through its one transport boundary with a fake opener (no
network): idempotent incremental ingestion, cross-branch history and release-window rollover,
independent-execution accounting, signature/disposition fidelity, untrusted and missing evidence,
the GET-only core-repository boundary, and durable recovery.
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LEDGER_PATH = ROOT / ".github" / "qualification" / "failure_ledger.py"
spec = importlib.util.spec_from_file_location("failure_ledger", LEDGER_PATH)
fl = importlib.util.module_from_spec(spec)
sys.modules["failure_ledger"] = fl
spec.loader.exec_module(fl)

REPO = "/repos/Xipher-Zero/downloadpulse"
SHA_A = "a" * 40
SHA_B = "b" * 40
TOKEN = "ghp_" + "Z" * 36


def playwright_zip(failures: list[tuple[str, int, str, str]], *, extra: dict | None = None) -> bytes:
    """failures: (file, line, title, message). Builds the executed-artifact archive layout."""
    specs = {}
    for file, line, title, message in failures:
        specs.setdefault(file, []).append({"title": title, "file": file, "line": line, "tests": [
            {"status": "unexpected", "results": [{"status": "failed", "error": {"message": message}}]}]})
    document = {"config": {"version": "1.62.1"},
                "suites": [{"title": file, "file": file, "specs": items} for file, items in specs.items()],
                "errors": []}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("results.json", json.dumps(document))
        archive.writestr("full-list.txt", "")
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return buffer.getvalue()


class FakeGitHub:
    """A fake opener: serves canned API answers, records every URL it is asked for."""

    def __init__(self):
        self.calls: list[str] = []
        self.headers: list[dict] = []
        self.runs: dict[str, list[dict]] = {"browser-runtime.yml": [], "tests.yml": []}
        self.jobs: dict[tuple[int, int], list[dict]] = {}
        self.artifacts: dict[int, list[dict]] = {}
        self.blobs: dict[str, bytes] = {}
        self.annotations: dict[int, list] = {}
        self.release = {"tag_name": "v1.0.14", "published_at": "2026-12-09T10:25:00Z"}
        self.total_override: int | None = None

    def add_run(self, workflow, run_id, *, branch="1.0.15", sha=SHA_A, conclusion="failure", attempt=1,
                created="2026-12-10T01:00:00Z", status="completed"):
        self.runs[workflow].append({"id": run_id, "run_attempt": attempt, "head_branch": branch, "head_sha": sha,
                                    "event": "push", "created_at": created, "status": status,
                                    "conclusion": conclusion})

    def __call__(self, url: str, headers: dict, max_bytes: int):
        self.calls.append(url)
        self.headers.append(dict(headers))
        path = url.removeprefix(fl.API_ROOT).split("?")[0]
        query = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&")) if "?" in url else {}
        page = int(query.get("page", 1))
        if path == REPO + "/releases/latest":
            return 200, json.dumps(self.release).encode(), url
        for workflow, runs in self.runs.items():
            if path == f"{REPO}/actions/workflows/{workflow}/runs":
                items = runs[(page - 1) * 100: page * 100] if page == 1 else []
                total = self.total_override if self.total_override is not None else len(runs)
                return 200, json.dumps({"total_count": total, "workflow_runs": items}).encode(), url
        if "/attempts/" in path and path.endswith("/jobs"):
            run_id, attempt = int(path.split("/runs/")[1].split("/")[0]), int(path.split("/attempts/")[1].split("/")[0])
            jobs = self.jobs.get((run_id, attempt), [])
            return 200, json.dumps({"total_count": len(jobs), "jobs": jobs}).encode(), url
        if path.endswith("/artifacts"):
            run_id = int(path.split("/runs/")[1].split("/")[0])
            items = self.artifacts.get(run_id, [])
            return 200, json.dumps({"total_count": len(items), "artifacts": items}).encode(), url
        if path.endswith("/annotations"):
            job_id = int(path.split("/check-runs/")[1].split("/")[0])
            return 200, json.dumps(self.annotations.get(job_id, [])).encode(), url
        if path in self.blobs:
            body = self.blobs[path]
            if len(body) > max_bytes:
                raise fl.LimitReached(f"response exceeds {max_bytes} bytes")
            return 200, body, url
        raise fl.TransportError("HTTP 404", status=404)

    def count(self, fragment: str) -> int:
        return sum(1 for url in self.calls if fragment in url)


def browser_failure(fake: FakeGitHub, run_id: int, *, attempt=1, sha=SHA_A, branch="1.0.15", shard=3, of=11,
                    failures=((("a.spec.js", 5, "case one", "Error: boom\nExpected: 1\nReceived: 2")),),
                    created="2026-12-10T01:00:00Z", latest_attempt=None, extra=None):
    if latest_attempt is None:
        fake.add_run("browser-runtime.yml", run_id, branch=branch, sha=sha, attempt=attempt, created=created)
    job_id = run_id * 10 + attempt
    fake.jobs[(run_id, attempt)] = [
        {"id": job_id, "name": f"browser-runtime {shard}/{of}", "conclusion": "failure"},
        *({"id": job_id * 100 + k, "name": f"browser-runtime {k}/{of}", "conclusion": "success"}
          for k in range(1, of + 1) if k != shard)]
    artifacts = fake.artifacts.setdefault(run_id, [])
    for k in range(1, of + 1):
        artifact_id = run_id * 1000 + attempt * 100 + k
        artifacts.append({"id": artifact_id, "name": f"browser-executed-{sha}-shard-{k - 1}-attempt-{attempt}",
                          "size_in_bytes": 1000, "expired": False})
        fake.blobs[f"{REPO}/actions/artifacts/{artifact_id}/zip"] = (
            playwright_zip(list(failures), extra=extra) if k == shard else playwright_zip([]))
    fake.annotations[job_id] = [{"title": "Browser qualification",
                                 "message": "INCONCLUSIVE (classifier exit 22). See the step summary."}]
    return job_id


def collector(fake: FakeGitHub, **limits) -> fl.ReadOnlyGitHub:
    return fl.ReadOnlyGitHub(opener=fake, token=TOKEN, limits=fl.Limits(**limits), sleep=lambda _s: None)


def collect(fake, ledger: Path, **options):
    options.setdefault("since", "2026-12-09T10:25:00Z")
    options.setdefault("until", "2026-12-11T00:00:00Z")
    client = collector(fake, **options.pop("limits", {}))
    return fl.collect(client, fl.Store(ledger), now=lambda: "2026-12-11T00:00:00Z", **options), client


# --------------------------------------------------------------------------------------
# Idempotent, incremental ingestion.
# --------------------------------------------------------------------------------------
def test_ingesting_the_same_evidence_twice_adds_nothing_and_fetches_no_artifact_again(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 101)
    first, client = collect(fake, tmp_path)
    assert first.new_observations == 1 and first.record["complete"]
    assert client.counters.by_kind == {"annotations": 1, "artifacts": 1, "artifact": 1, "jobs": 1, "runs": 2}
    # Only the failed shard's own result artifact is downloaded, never the ten that passed.
    assert fake.count("/actions/artifacts/") == 1

    fake.calls.clear()
    second, client = collect(fake, tmp_path)
    assert second.new_observations == 0
    assert second.record["run_attempts_skipped_already_final"] == 1
    assert fake.count("/zip") == 0 and fake.count("/jobs") == 0 and fake.count("/logs") == 0
    assert client.counters.by_kind == {"runs": 2}
    assert len(fl.Store(tmp_path).observations) == 1

    # A later run is still discovered by the same incremental collection.
    browser_failure(fake, 102, created="2026-12-10T05:00:00Z")
    third, _ = collect(fake, tmp_path)
    assert third.new_observations == 1 and fake.count("/zip") == 1
    assert len(fl.Store(tmp_path).collections) == 3


def test_a_run_still_in_progress_is_pending_and_is_revisited(tmp_path) -> None:
    fake = FakeGitHub()
    fake.add_run("browser-runtime.yml", 201, status="in_progress", conclusion=None)
    collect(fake, tmp_path)
    assert fl.Store(tmp_path).runs["201/1"]["state"] == "pending"
    fake.runs["browser-runtime.yml"].clear()
    browser_failure(fake, 201)
    result, _ = collect(fake, tmp_path)
    assert result.new_observations == 1 and fl.Store(tmp_path).runs["201/1"]["state"] == "complete"


# --------------------------------------------------------------------------------------
# Cross-branch history, release-window rollover, incomplete pagination.
# --------------------------------------------------------------------------------------
def test_dependency_branches_are_collected_and_an_old_unresolved_family_survives_rollover(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 301, branch="dependabot/npm_and_yarn/frontend/browser/playwright-x", created="2026-12-09T12:00:00Z")
    collect(fake, tmp_path)
    old = next(iter(fl.Store(tmp_path).observations.values()))
    (tmp_path / fl.FAMILIES).write_text(json.dumps({"schema_version": 1, "families": [family(
        "old-open-family", "unresolved", [{"case_id": old["case_id"], "signature_id": "*"}])]}))

    # The next release's default window starts after the old observation; the record stays visible.
    fake.release = {"tag_name": "v1.0.15", "published_at": "2026-12-20T00:00:00Z"}
    fake.runs["browser-runtime.yml"].clear()
    browser_failure(fake, 302, created="2026-12-21T00:00:00Z",
                    failures=(("b.spec.js", 9, "case two", "Error: other"),))
    result, _ = collect(fake, tmp_path, since=None, until="2026-12-22T00:00:00Z")
    assert result.record["window"] == {"since": "2026-12-20T00:00:00Z", "until": "2026-12-22T00:00:00Z",
                                       "anchor": "v1.0.15"}
    summary = fl.summarize(fl.Store(tmp_path))
    (entry,) = [f for f in summary["families"] if f["family"] == "old-open-family"]
    assert entry["status"] == "unresolved" and entry["branches"] == ["dependabot/npm_and_yarn/frontend/browser/playwright-x"]
    assert [s["case_id"] for s in summary["single"]] == ["b.spec.js › case two"]


def test_pagination_that_stops_short_is_reported_and_the_collection_is_not_complete(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 401)
    fake.total_override = 250
    result, _ = collect(fake, tmp_path, limits={"max_pages": 1})
    assert not result.record["complete"]
    assert any("pagination stopped at 1 of 250" in gap for gap in result.record["gaps"])


# --------------------------------------------------------------------------------------
# Independent recurrence.
# --------------------------------------------------------------------------------------
def test_rerun_attempts_count_as_executions_but_duplicate_or_isolated_evidence_never_does(tmp_path) -> None:
    fake = FakeGitHub()
    # Attempt 1 and its rerun (attempt 2) on the same commit; the archive also carries a nested
    # isolated-run result that must never count as an execution.
    nested = {"isolated/results.json": json.dumps({"suites": [{"title": "a.spec.js", "file": "a.spec.js", "specs": [
        {"title": "isolated only", "file": "a.spec.js", "line": 9,
         "tests": [{"status": "unexpected", "results": [{"status": "failed", "error": {"message": "Error: isolated"}}]}]}]}]})}
    browser_failure(fake, 501, attempt=2, extra=nested)
    browser_failure(fake, 501, attempt=1, latest_attempt=2, extra=nested)
    collect(fake, tmp_path)
    collect(fake, tmp_path)  # duplicate retrieval
    store = fl.Store(tmp_path)
    assert len(store.observations) == 2
    assert {o["case_id"] for o in store.observations.values()} == {"a.spec.js › case one"}
    (group,) = fl.summarize(store)["recurring"]
    assert group["independent_executions"] == 2 and group["distinct_commits"] == 1 and group["runs"] == ["501/1", "501/2"]


# --------------------------------------------------------------------------------------
# Signature and disposition fidelity.
# --------------------------------------------------------------------------------------
def family(fid, status, members, **extra):
    base = {"id": fid, "title": "t", "status": status, "kind": "intermittent", "domain": "browser",
            "members": members, "design": "d", "cause": {"classification": "unknown", "confidence": "unknown"},
            "materiality": "m", "rationale": "r", "evidence": ["ref"], "correction": None, "closure": None,
            "residual": "", "related": [], "history": [{"date": "2026-12-09", "status": status, "note": "n"}]}
    base.update(extra)
    return base


def test_different_mechanisms_stay_apart_and_a_later_observation_never_closes_or_reopens_by_itself(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 601, failures=(("a.spec.js", 5, "case one", "Error: first-frame drop\nExpected: < 17.36"),))
    browser_failure(fake, 602, failures=(("a.spec.js", 5, "case one", "Error: emit lost\nExpected: false"),),
                    created="2026-12-10T02:00:00Z")
    browser_failure(fake, 603, branch="dependabot/x", failures=(("q.spec.js", 3, "U3", "Expected: flex-end"),),
                    created="2026-12-10T03:00:00Z")
    browser_failure(fake, 604, branch="dependabot/x", failures=(("q.spec.js", 3, "U3", "Expected: flex-end"),),
                    created="2026-12-10T04:00:00Z")
    collect(fake, tmp_path)
    summary = fl.summarize(fl.Store(tmp_path))
    assert sorted(len(s["signatures"]) for s in summary["single"]) == [1, 1]   # two mechanisms, two groups
    (compat,) = summary["branch_specific"]
    assert compat["case_id"] == "q.spec.js › U3" and compat["independent_executions"] == 2

    # A corrected family observed again after its closure is flagged, never silently reopened or kept closed.
    case = next(o for o in fl.Store(tmp_path).observations.values() if o["case_id"] == "q.spec.js › U3")
    closed = family("u3-corrected", "corrected", [{"case_id": case["case_id"], "signature_id": case["signature_id"]}],
                    correction={"commit": SHA_B, "description": "fix"},
                    closure={"qualification_runs": ["1"], "rationale": "proven"})
    families_path = tmp_path / fl.FAMILIES
    families_path.write_text(json.dumps({"schema_version": 1, "families": [closed]}))
    before = families_path.read_bytes()
    browser_failure(fake, 605, branch="dependabot/x", failures=(("q.spec.js", 3, "U3", "Expected: flex-end"),),
                    created="2026-12-10T06:00:00Z")
    collect(fake, tmp_path)
    assert families_path.read_bytes() == before                      # the collector never writes dispositions
    (entry,) = [f for f in fl.summarize(fl.Store(tmp_path))["families"] if f["family"] == "u3-corrected"]
    assert entry["status"] == "corrected" and entry["observed_after_closure"] is True
    assert "OBSERVED AFTER CLOSURE" in fl.render_markdown(fl.summarize(fl.Store(tmp_path)))
    # Same day as the closure: decided by closure.closed_at, not by the date.
    for closed_at, expected in (("2026-12-10T05:59:59Z", True), ("2026-12-10T06:00:00Z", False)):
        timed = {**closed, "closure": {**closed["closure"], "closed_at": closed_at},
                 "history": [{"date": "2026-12-10", "status": "corrected", "note": "n"}]}
        assert fl._after_closure(timed, "2026-12-10T06:00:00Z") is expected
    bad = {**closed, "closure": {**closed["closure"], "closed_at": "yesterday"}}
    assert any("closed_at" in p for p in fl.validate_families({"schema_version": 1, "families": [bad]}))


def test_a_closure_without_evidence_is_rejected() -> None:
    bare = family("closed-on-a-pass", "corrected", [{"case_id": "x", "signature_id": "*"}])
    problems = fl.validate_families({"schema_version": 1, "families": [bare]})
    assert any("correction.commit" in p for p in problems) and any("qualification_runs" in p for p in problems)
    drift = family("drift", "valid-test", [{"case_id": "y"}], closure={"rationale": "sound"},
                   history=[{"date": "2026-12-09", "status": "unresolved", "note": "n"}])
    assert any("last history entry" in p for p in fl.validate_families({"schema_version": 1, "families": [drift]}))


def test_a_spec_file_never_claims_a_case_and_exact_signatures_win(tmp_path) -> None:
    observation = {"case_id": "p.spec.js › one", "signature_id": "sha256:" + "1" * 64}
    spec_level = family("carried-spec", "unresolved", [{"spec": "p.spec.js"}])
    any_signature = family("case-any", "unresolved", [{"case_id": "p.spec.js › one", "signature_id": "*"}])
    exact = family("case-exact", "unresolved", [{"case_id": "p.spec.js › one", "signature_id": observation["signature_id"]}])
    assert fl.match_family([spec_level], observation) is None          # never grouped by file name
    assert fl.match_family([spec_level, any_signature], observation)["id"] == "case-any"
    assert fl.match_family([spec_level, any_signature, exact], observation)["id"] == "case-exact"
    assert fl.validate_families({"schema_version": 1, "families": [spec_level, any_signature, exact]}) == []
    # A new failure in a carried spec file stays in its own exact bucket, with the family only as a lead.
    fake = FakeGitHub()
    browser_failure(fake, 1401, failures=(("p.spec.js", 7, "one", "Error: a new deterministic regression"),))
    (tmp_path / fl.FAMILIES).write_text(json.dumps({"schema_version": 1, "families": [spec_level]}))
    collect(fake, tmp_path)
    summary = fl.summarize(fl.Store(tmp_path))
    (single,) = summary["single"]
    assert single["case_id"] == "p.spec.js › one" and single["candidate_families"] == ["carried-spec"]
    (carried,) = summary["families"]
    assert carried["independent_executions"] == 0
    assert "(candidate: `carried-spec`)" in fl.render_markdown(summary)


# --------------------------------------------------------------------------------------
# Missing, malformed and untrusted evidence.
# --------------------------------------------------------------------------------------
def test_untrusted_log_text_is_bounded_redacted_inert_and_never_invents_a_case(tmp_path) -> None:
    fake = FakeGitHub()
    fake.add_run("tests.yml", 701)
    fake.jobs[(701, 1)] = [{"id": 7011, "name": "contract 2/8", "conclusion": "failure"},
                           {"id": 7012, "name": "security", "conclusion": "failure"},
                           {"id": 7013, "name": "runtime 1/3", "conclusion": "cancelled"}]
    fake.artifacts[701] = [{"id": 70101, "name": f"pytest-executed-{SHA_A}-contract-1-attempt-1",
                            "size_in_bytes": 10, "expired": False}]
    fake.blobs[f"{REPO}/actions/artifacts/70101/zip"] = b"not a zip"
    hostile = ("x" * 5000) + "\x1b]8;;https://evil.example/\x07click\x1b]8;;\x07 `| [link](http://e) "
    log = "\n".join([
        "2026-12-10T01:00:00.0000000Z \x1b[31mFAILED tests/test_x.py::test_case - assert " + hostile
        + " token=" + TOKEN + " Authorization: Bearer abcdefghijkl",
        "2026-12-10T01:00:01.0000000Z FAILED tests/test_x.py::test_case - assert short",
    ])
    fake.blobs[f"{REPO}/actions/jobs/7011/logs"] = log.encode()
    fake.blobs[f"{REPO}/actions/jobs/7012/logs"] = b"2026-12-10T01:00:00Z pip-audit found 1 vulnerability\n"
    result, _ = collect(fake, tmp_path, workflows=("tests.yml",))
    store = fl.Store(tmp_path)
    run = store.runs["701/1"]
    assert run["state"] == "partial" and not result.record["complete"]
    assert any("not a readable zip" in gap for gap in run["gaps"])
    assert any("security failed without an identifiable test case" in gap for gap in run["gaps"])
    by_case = {o["case_id"]: o for o in store.observations.values()}
    assert set(by_case) == {"tests/test_x.py::test_case", "job:tests.yml:security", "job:tests.yml:runtime 1/3"}
    case = by_case["tests/test_x.py::test_case"]
    stored = (tmp_path / fl.OBSERVATIONS).read_text()
    assert TOKEN not in stored and "abcdefghijkl" not in stored and "\x1b" not in stored and "\x07" not in stored
    assert case["signature_truncated"] and len(case["signature"]) <= fl.MAX_SIGNATURE_CHARS
    assert case["signature_id"].startswith("sha256:") and case["evidence"] == {"kind": "job-log", "job_id": 7011,
                                                                             "name": "contract 2/8"}
    assert by_case["job:tests.yml:runtime 1/3"]["incomplete_execution"] is True   # cancellation is not a test failure
    report = fl.render_markdown(fl.summarize(store))
    assert "\x1b" not in report and "\x07" not in report and TOKEN not in report and "abcdefghijkl" not in report
    hostile_lines = [line for line in report.splitlines() if "test_x.py" in line]
    assert hostile_lines
    for line in hostile_lines:
        segments = line.split("`")
        assert len(segments) % 2 == 1                           # every code span is closed
        markup = "".join(segments[0::2])                        # text outside code spans
        assert "](http" not in markup and "evil.example" not in markup and "[link]" not in markup
        assert line.count("|") == 9                             # an untrusted pipe cannot add table cells


def test_a_cancelled_job_keeps_both_its_case_evidence_and_its_incomplete_execution(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 1201)
    fake.jobs[(1201, 1)][0]["conclusion"] = "cancelled"
    collect(fake, tmp_path)
    observations = list(fl.Store(tmp_path).observations.values())
    assert sorted((o["case_id"], o["incomplete_execution"]) for o in observations) == [
        ("a.spec.js › case one", False), ("job:browser-runtime.yml:browser-runtime 3/11", True)]
    assert fake.count("/logs") == 0


def test_an_expired_artifact_falls_back_to_the_log_and_the_gap_is_final(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 801)
    for artifact in fake.artifacts[801]:
        artifact["expired"] = True
    fake.blobs[f"{REPO}/actions/jobs/8011/logs"] = (
        "2026-12-10T01:00:00Z   1) a.spec.js:5:3 › case one ─────\n"
        "2026-12-10T01:00:00Z     Error: boom\n2026-12-10T01:00:00Z     Expected: 1\n"
        "2026-12-10T01:00:00Z     > 7 |   expect(a).toBe(1);\n").encode()
    collect(fake, tmp_path)
    store = fl.Store(tmp_path)
    (observation,) = store.observations.values()
    assert observation["case_id"] == "a.spec.js › case one" and observation["evidence"]["kind"] == "job-log"
    assert store.runs["801/1"]["state"] == "unavailable"


def test_an_expired_log_is_a_final_gap(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 1501)
    for artifact in fake.artifacts[1501]:
        artifact["expired"] = True
    real = fake.__call__

    def gone(url, headers, max_bytes):
        if url.endswith("/actions/jobs/15011/logs"):
            fake.calls.append(url)
            raise fl.TransportError("HTTP 410", status=410)
        return real(url, headers, max_bytes)

    client = fl.ReadOnlyGitHub(opener=gone, token=TOKEN, sleep=lambda _s: None)
    fl.collect(client, fl.Store(tmp_path), since="2026-12-09T00:00:00Z", until="2026-12-11T00:00:00Z",
               now=lambda: "2026-12-11T00:00:00Z")
    assert fl.Store(tmp_path).runs["1501/1"]["state"] == "unavailable"


def test_an_artifact_without_its_result_file_is_final_and_its_case_comes_from_the_log(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 1301)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("full-list.txt", "")
    fake.blobs[f"{REPO}/actions/artifacts/{1301 * 1000 + 100 + 3}/zip"] = buffer.getvalue()
    fake.blobs[f"{REPO}/actions/jobs/13011/logs"] = b"2026-12-10T01:00:00Z   1) a.spec.js:5:3 \xe2\x80\xba case one\n"
    collect(fake, tmp_path)
    assert fl.Store(tmp_path).runs["1301/1"]["state"] == "unavailable"
    (observation,) = fl.Store(tmp_path).observations.values()
    assert observation["case_id"] == "a.spec.js › case one" and observation["evidence"]["kind"] == "job-log"
    fake.calls.clear()
    collect(fake, tmp_path)
    assert fake.count("/zip") == 0 and fake.count("/logs") == 0


# --------------------------------------------------------------------------------------
# No qualification side effects: the one GET-only core-repository boundary.
# --------------------------------------------------------------------------------------
@pytest.mark.parametrize("method, path, params", [
    ("POST", REPO + "/actions/workflows/tests.yml/dispatches", None),
    ("DELETE", REPO + "/actions/runs/1", None),
    ("PATCH", REPO + "/releases/latest", None),
    ("GET", REPO + "/actions/workflows/tests.yml/dispatches", None),
    ("GET", REPO + "/actions/runs/1/rerun", None),
    ("GET", "/repos/Xipher-Zero/downloadpulse-extension/actions/runs/1", None),
    ("GET", "/repos/Xipher-Zero/downloadpulse-site/actions/workflows/tests.yml/runs", None),
    ("GET", "https://evil.example" + REPO + "/actions/runs/1", None),
    ("GET", REPO + "/actions/runs/1/../../../../user", None),
    ("GET", REPO + "/actions/runs/1", {"per_page": "100&x=1"}),
    ("GET", REPO + "/actions/runs/1", {"callback": "x"}),
    ("GET", REPO + "/actions/runs/1\n", None),
    ("GET", REPO + "/actions/runs/1", {"per_page": "100\n"}),
])
def test_the_boundary_refuses_writes_and_out_of_scope_targets_before_any_transport(method, path, params) -> None:
    fake = FakeGitHub()
    client = collector(fake)
    with pytest.raises(fl.BoundaryRefusal):
        client.request(method, path, params, kind="probe", max_bytes=10)
    assert fake.calls == [] and client.counters.requests == 0 and client.counters.refused == 1


def test_the_collector_itself_only_ever_reaches_the_boundary_and_hides_the_credential(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 901)
    _, client = collect(fake, tmp_path)
    assert fake.calls and all(url.startswith(fl.API_ROOT + REPO + "/") for url in fake.calls)
    assert TOKEN not in repr(client) and TOKEN not in (tmp_path / fl.COLLECTIONS).read_text()
    with pytest.raises(fl.BoundaryRefusal):
        fl.collect(client, fl.Store(tmp_path), since="2026-12-09T00:00:00Z", until="2026-12-10T00:00:00Z",
                   workflows=("release-promotion.yml",))
    # Credentials are attached unredirected: a redirect to artifact storage never carries them.
    request = urllib.request.Request(fl.API_ROOT + REPO + "/actions/artifacts/1/zip")
    request.add_unredirected_header("Authorization", "Bearer secret")
    follow = fl._NoCredentialRedirect().redirect_request(request, None, 302, "Found", {},
                                                         "https://storage.example/blob?sig=x")
    assert follow.get_header("Authorization") is None and not follow.unredirected_hdrs
    with pytest.raises(fl.TransportError):
        fl._NoCredentialRedirect().redirect_request(request, None, 302, "Found", {}, "http://storage.example/")


def test_no_execution_path_can_change_qualification() -> None:
    source = LEDGER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    subprocess_calls = [c for c in calls if isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)
                        and c.func.value.id == "subprocess"]
    assert len(subprocess_calls) == 1
    argv = subprocess_calls[0].args[0]
    assert isinstance(argv, ast.List) and [e.value for e in argv.elts] == ["gh", "auth", "token"]
    assert "shell=True" not in source and "os.system" not in source and "eval(" not in source
    code = source.replace(ast.get_docstring(tree, clean=False), "")
    assert "known_flakes" not in code  # never reads or writes the known-flake registry
    workflows = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / ".github" / "workflows").glob("*.yml"))
    assert "failure_ledger" not in workflows and "ledger/" not in workflows  # nothing in CI consumes the record
    classifier = (ROOT / ".github" / "qualification" / "failure_classifier.py").read_text(encoding="utf-8")
    assert "ledger" not in classifier


# --------------------------------------------------------------------------------------
# Durable recovery and bounded cost.
# --------------------------------------------------------------------------------------
def test_an_interrupted_save_loses_no_disposition_and_the_next_collection_recovers(tmp_path, monkeypatch) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 1001)
    families_path = tmp_path / fl.FAMILIES
    families_path.write_text(json.dumps({"schema_version": 1, "families": []}))
    real_write = fl._write_atomic

    def interrupted(path, text):
        if path.name == fl.RUNS:
            raise KeyboardInterrupt
        real_write(path, text)

    monkeypatch.setattr(fl, "_write_atomic", interrupted)
    with pytest.raises(KeyboardInterrupt):
        collect(fake, tmp_path)
    monkeypatch.setattr(fl, "_write_atomic", real_write)
    assert len(fl.Store(tmp_path).observations) == 1 and not fl.Store(tmp_path).runs
    assert json.loads(families_path.read_text()) == {"schema_version": 1, "families": []}
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]  # no stray temporaries

    result, client = collect(fake, tmp_path)   # a fresh invocation loads the prior state
    assert result.new_observations == 0 and len(fl.Store(tmp_path).observations) == 1
    assert fl.Store(tmp_path).runs["1001/1"]["state"] == "complete"
    assert all((tmp_path / name).stat().st_mode & 0o777 == 0o644 for name in (fl.OBSERVATIONS, fl.RUNS, fl.COLLECTIONS))
    cost = result.record["cost"]
    assert cost["requests"] == client.counters.requests == 6 and 0 < cost["bytes"] < 20_000


def test_limits_stop_the_collection_with_an_explicit_gap(tmp_path) -> None:
    fake = FakeGitHub()
    browser_failure(fake, 1101)
    browser_failure(fake, 1102, created="2026-12-10T02:00:00Z")
    result, client = collect(fake, tmp_path, limits={"max_requests": 4})
    assert client.counters.requests == 4 and not result.record["complete"]
    assert result.record["stopped"] == "request limit 4 reached"


def test_job_unit_pairing_and_log_parsing() -> None:
    names = ["contract 1/8", "contract 4/8", "runtime 3/3", "browser-runtime 10/11", "inventory"]
    units = [f"contract-{i}" for i in range(8)] + ["runtime-8", "runtime-9", "runtime-10"] + \
            [f"shard-{i}" for i in range(11)]
    assert fl.job_unit_map(names, units) == {"contract 1/8": "contract-0", "contract 4/8": "contract-3",
                                             "runtime 3/3": "runtime-10", "browser-runtime 10/11": "shard-9"}
    assert fl.job_unit_map(["contract 4/8"], units[:7]) == {}   # incomplete set: never guess
    failures = fl.parse_job_log("\n".join([
        "2026-12-10T01:00:00Z   1) d.spec.js:804:1 › Global Pause › settles ─────",
        "2026-12-10T01:00:00Z     Error: expect(received).toBe(expected)",
        "2026-12-10T01:00:00Z     Call Log:",
        "2026-12-10T01:00:00Z     - Timeout 8000ms",
        "2026-12-10T01:00:00Z     > 871 |   await expect.poll(x).toBe(false);",
        "2026-12-10T01:00:00Z   1) d.spec.js:804:1 › Global Pause › settles ─────",
        "2026-12-10T01:00:00Z FAILED tests/test_y.py::test_z - assert 1 == 2",
    ]))
    by_case = {f.case_id: f for f in failures}
    assert set(by_case) == {"d.spec.js › Global Pause › settles", "tests/test_y.py::test_z"}
    assert by_case["d.spec.js › Global Pause › settles"].signature.endswith("await expect.poll(x).toBe(false);")
    assert by_case["tests/test_y.py::test_z"].signature == "failure|assert 1 == 2"
