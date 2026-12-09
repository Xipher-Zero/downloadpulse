"""Image's two event-exclusive job paths (``.github/workflows/image.yml``).

A push (or an authorized publishing dispatch) runs ONE job, ``publish``: the
build and smoke qualification of ``build-and-smoke-test`` -- the same steps, as
YAML aliases of the anchored ones, never a copy -- and then, on the same
runner, the immutable publication. Every other event runs
``build-and-smoke-test`` alone, with the workflow's read-only token. So a
publication never waits for a second runner after its smoke test, and a pull
request never holds package-write authority.

The two ``if:`` expressions are evaluated here, for every event shape the
workflow accepts, by a small evaluator of exactly the expression grammar they
use; the checks run on the parsed workflow and on its text.

The reduced hotfix lane adds a third exclusive path, ``hotfix-publish``: only an
explicit dispatch with ``hotfix`` (and without ``publish_sha``) from a 1.0.<n>
release branch, which runs the same smoke steps (aliases again) and publishes
the amd64-only ``sha-<sha>-amd64``. Every event without ``hotfix`` takes
exactly the path it took before (``CASES``)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "image.yml"
SMOKE = ["Checkout", "Read application version", "Log in to Docker Hub", "Set up Docker Buildx",
         "Generate test image metadata", "Build test image", "Log out of Docker Hub", "Smoke test image"]
PUBLICATION = ["Log in to GHCR", "Generate immutable SHA tag", "Verify generated image metadata and immutable tag policy",
               "Check for an existing candidate for this source SHA",
               "Log in to Docker Hub for the multi-architecture build", "Build and publish",
               "Log out of Docker Hub after the multi-architecture build",
               "Select the immutable candidate digest", "Verify candidate digest and OCI identity"]


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict:
    return _workflow()["jobs"]


def _flat(expression: str) -> str:
    return re.sub(r"\s+", " ", expression).strip()


def _evaluate(expression: str, *, event: str, ref: str, publish_sha: bool, hotfix: bool = False) -> bool:
    """The job condition for one event, in exactly the grammar these two
    conditions use: ``!``, ``||``, ``&&``, parentheses, ``==`` on string
    literals, ``startsWith(github.ref, '...')``, ``github.event_name``,
    ``github.ref``, ``inputs.publish_sha`` (also negated) and ``inputs.hotfix``.
    Anything else is refused."""
    text = _flat(expression)
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    python = text
    python = re.sub(r"startsWith\(github\.ref, '([^']*)'\)", lambda m: f"REF.startswith({m.group(1)!r})", python)
    python = python.replace("!inputs.publish_sha", " not PUBLISH").replace("inputs.hotfix", "HOTFIX")
    python = python.replace("github.event_name", "EVENT").replace("github.ref", "REF").replace("inputs.publish_sha", "PUBLISH")
    python = python.replace("||", " or ").replace("&&", " and ").replace("!(", " not (")
    leftover = re.sub(r"'[^']*'|\b(?:REF|EVENT|PUBLISH|HOTFIX|or|and|not|startswith)\b|[()=.\s]", "", python)
    assert leftover == "", f"unexpected expression syntax: {leftover!r} in {text!r}"
    return bool(eval(python, {"__builtins__": {}},  # noqa: S307
                     {"REF": ref, "EVENT": event, "PUBLISH": publish_sha, "HOTFIX": hotfix}))


PATHS = ("build-and-smoke-test", "publish", "hotfix-publish")


# (event, ref, publish_sha) -> the one job that runs
CASES = [
    ("push", "refs/heads/1.0.14", False, "publish"),
    ("push", "refs/heads/main", False, "publish"),
    ("push", "refs/heads/staging/x", False, "publish"),
    ("push", "refs/tags/v1.0.14", False, "publish"),
    ("push", "refs/tags/internal-v1.0.14", False, "publish"),
    ("pull_request", "refs/pull/7/merge", False, "build-and-smoke-test"),
    ("pull_request", "refs/pull/7/merge", True, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/main", True, "publish"),
    ("workflow_dispatch", "refs/heads/feature/x", True, "publish"),
    ("workflow_dispatch", "refs/heads/fix/x", True, "publish"),
    ("workflow_dispatch", "refs/heads/chore/x", True, "publish"),
    ("workflow_dispatch", "refs/heads/main", False, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/1.0.14", True, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/staging/x", True, "build-and-smoke-test"),
]


# The hotfix lane (hotfix true): (event, ref, publish_sha) -> the one job that runs.
HOTFIX_CASES = [
    ("workflow_dispatch", "refs/heads/1.0.14", False, "hotfix-publish"),
    ("workflow_dispatch", "refs/heads/1.0.11", False, "hotfix-publish"),
    ("workflow_dispatch", "refs/heads/main", False, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/staging/1.0.11", False, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/hotfix-lane", False, "build-and-smoke-test"),
    ("workflow_dispatch", "refs/heads/feature/x", False, "build-and-smoke-test"),
    # publish_sha wins on its own refs and never combines with a hotfix publication
    ("workflow_dispatch", "refs/heads/main", True, "publish"),
    ("workflow_dispatch", "refs/heads/1.0.14", True, "build-and-smoke-test"),
    # a push never reads the dispatch input: it publishes the multi-architecture candidate
    ("push", "refs/heads/1.0.14", False, "publish"),
]


@pytest.mark.parametrize("event,ref,publish_sha,expected", CASES)
def test_every_event_takes_exactly_one_path(event, ref, publish_sha, expected):
    jobs = _jobs()
    runs = {name for name in PATHS
            if _evaluate(jobs[name]["if"], event=event, ref=ref, publish_sha=publish_sha)}
    assert runs == {expected}


@pytest.mark.parametrize("event,ref,publish_sha,expected", HOTFIX_CASES)
def test_a_hotfix_dispatch_takes_exactly_one_path(event, ref, publish_sha, expected):
    jobs = _jobs()
    runs = {name for name in PATHS
            if _evaluate(jobs[name]["if"], event=event, ref=ref, publish_sha=publish_sha, hotfix=True)}
    assert runs == {expected}


def test_the_two_conditions_are_exact_complements():
    jobs = _jobs()
    publishes = _flat(jobs["publish"]["if"])
    hotfix = _flat(jobs["hotfix-publish"]["if"])
    smoke = _flat(jobs["build-and-smoke-test"]["if"])
    assert smoke == f"${{{{ !( {publishes} || {hotfix} ) }}}}"
    # The normal publishing condition is the one it has always been.
    assert publishes == ("github.event_name == 'push' || ( github.event_name == 'workflow_dispatch' && "
                         "inputs.publish_sha && ( github.ref == 'refs/heads/main' || "
                         "startsWith(github.ref, 'refs/heads/feature/') || startsWith(github.ref, 'refs/heads/fix/') || "
                         "startsWith(github.ref, 'refs/heads/chore/') ) )")
    assert hotfix == ("github.event_name == 'workflow_dispatch' && inputs.hotfix && !inputs.publish_sha && "
                      "startsWith(github.ref, 'refs/heads/1.0.')")
    assert set(_workflow().get("on", _workflow().get(True))) == {"push", "pull_request", "workflow_dispatch"}


def test_the_non_publishing_path_holds_no_publication_authority():
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read"}
    smoke = workflow["jobs"]["build-and-smoke-test"]
    assert "permissions" not in smoke and "needs" not in smoke and "outputs" not in smoke
    assert [step["name"] for step in smoke["steps"]] == SMOKE
    body = yaml.safe_dump(smoke)
    for forbidden in ("ghcr.io", "GITHUB_TOKEN", "packages: write", "push: true", "login-action", "setup-qemu"):
        assert forbidden not in body, forbidden


def test_publication_runs_the_same_smoke_qualification_first_on_its_own_runner():
    jobs = _jobs()
    publish = jobs["publish"]
    assert "needs" not in publish                                    # no handoff to wait for
    # No signing scope: the attest job alone holds id-token and attestations (1.0.8).
    assert publish["permissions"] == {"contents": "read", "packages": "write"}
    assert set(publish["outputs"]) == {"candidate_ref", "candidate_digest", "candidate_reused", "pushed_digest"}
    names = [step["name"] for step in publish["steps"]]
    smoke_steps = [step for step in publish["steps"] if step["name"] in SMOKE]
    # The very same steps, in the same order, with identical bodies.
    assert smoke_steps == jobs["build-and-smoke-test"]["steps"]
    # QEMU only adds emulation; every smoke step precedes any registry login or push.
    assert names[: len(SMOKE) + 1] == SMOKE[:3] + ["Set up QEMU"] + SMOKE[3:]
    assert names[len(SMOKE) + 1:] == PUBLICATION
    ids = [step["id"] for step in publish["steps"] if "id" in step]
    assert len(ids) == len(set(ids))


def test_the_smoke_steps_exist_once_as_text_and_are_reused_by_alias():
    text = WORKFLOW.read_text(encoding="utf-8")
    for anchor, name in (("checkout", "Checkout"), ("read-version", "Read application version"),
                         ("docker-hub-login", "Log in to Docker Hub"), ("setup-buildx", "Set up Docker Buildx"),
                         ("test-image-metadata", "Generate test image metadata"), ("build-test-image", "Build test image"),
                         ("docker-hub-logout", "Log out of Docker Hub"),
                         ("smoke-test-image", "Smoke test image")):
        assert text.count(f"- &{anchor}\n        name: {name}\n") == 1, anchor
        # publish and hotfix-publish, by alias
        assert text.count(f"- *{anchor}\n") == 2, anchor
        assert text.count(f"name: {name}\n") == 1, name
    assert "<<:" not in text                                          # merge keys are not supported by Actions


def test_the_testing_alias_follows_the_one_publishing_job():
    jobs = _jobs()
    alias = jobs["testing-alias"]
    # Publication, then its signed provenance, then its verification; only then the alias.
    assert jobs["attest"]["needs"] == "publish" and jobs["provenance"]["needs"] == ["publish", "attest"]
    assert alias["needs"] == "provenance"
    assert alias["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/1.0.14'"


def test_the_hotfix_path_runs_the_same_smoke_qualification_then_publishes_amd64_only():
    jobs = _jobs()
    hotfix = jobs["hotfix-publish"]
    assert "needs" not in hotfix
    assert hotfix["permissions"] == {"contents": "read", "packages": "write"}
    steps = hotfix["steps"]
    # The very smoke steps of every other path, first and in order, before any registry login.
    assert steps[: len(SMOKE)] == jobs["build-and-smoke-test"]["steps"]
    names = [step["name"] for step in steps]
    assert names[len(SMOKE):] == [
        "Verify the hotfix ref and amd64 tag identity", "Log in to GHCR for the hotfix amd64 candidate",
        "Check for an existing hotfix amd64 candidate", "Log in to Docker Hub for the hotfix amd64 build",
        "Push the hotfix amd64 candidate", "Log out of Docker Hub after the hotfix amd64 build",
        "Select and verify the hotfix amd64 candidate"]
    push = next(step for step in steps if step["name"] == "Push the hotfix amd64 candidate")
    assert push["if"] == "steps.hotfix_existing.outputs.exists != 'true'"
    assert push["with"]["platforms"] == "linux/amd64" and push["with"]["push"] is True
    assert push["with"]["tags"] == "${{ steps.hotfix_identity.outputs.candidate_ref }}"
    assert push["with"]["provenance"] == "mode=max" and push["with"]["sbom"] is True
    identity = next(step for step in steps if step["name"] == "Verify the hotfix ref and amd64 tag identity")["run"]
    assert 'candidate_ref=${IMAGE_NAME}:sha-${GITHUB_SHA}-amd64' in identity
    assert "^refs/heads/1\\.0\\.[0-9]+$" in identity and "^(${QUALIFYING_REFS})$" in identity
    verify = next(step for step in steps if step["name"] == "Select and verify the hotfix amd64 candidate")["run"]
    assert """[ "$platforms" = '["amd64"]' ]""" in verify
    existing = next(step for step in steps if step["name"] == "Check for an existing hotfix amd64 candidate")["run"]
    assert "refusing to reuse or overwrite" in existing and "Unable to determine whether" in existing
    # Signed and verified as the multi-architecture candidate is; never the testing alias.
    assert jobs["hotfix-attest"]["needs"] == "hotfix-publish"
    assert jobs["hotfix-provenance"]["needs"] == ["hotfix-publish", "hotfix-attest"]
    assert jobs["testing-alias"]["needs"] == "provenance"
    # Its own concurrency group: a hotfix never queues behind the push run's arm64 build,
    # and a push's group is unchanged (image-<sha>).
    head = WORKFLOW.read_text(encoding="utf-8").split("\njobs:")[0]
    assert ("group: image-${{ github.sha }}${{ (github.event_name == 'workflow_dispatch' && inputs.hotfix) "
            "&& '-hotfix-amd64' || '' }}") in head
