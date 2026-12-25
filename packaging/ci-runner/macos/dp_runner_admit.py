#!/usr/bin/python3 -I
"""Whether this Mac runs the job it was just given: exit 0 admits it. Asked by the runner's job-started hook,
admit.sh, before the job's first step; anything but 0 makes admit.sh end the runner. The workflow file is
the job author's, so nothing the workflow says counts: the hook is started without the job's `env:`, and what the
runner itself reports (GITHUB_RUN_ID) serves only to look the run up. The facts are GitHub's own record of that
run, read from its public API without a credential:

  * the run is of this repository, by id, not from a fork;
  * its workflow is one this Mac builds for, started by an allowed event;
  * its branch is a release branch, and is a branch, not a tag of that name;
  * the one job GitHub says is running on THIS runner (by the runner's id) belongs to that run and attempt.

Any other answer, an unreadable one or none refuses the job. What this cannot tell: whether the commit on a
release branch is a good one. Whoever may push there may run code here.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request

CONFIG = "/usr/local/dp-runner-supervisor/admission.json"
ATTEMPTS, PAUSE_SECONDS = 6, 5      # GitHub's record of a job may follow its start by seconds
MOST_BYTES = 8_000_000


class Refused(Exception):
    """GitHub's record says no: nothing to wait for."""


class NotYet(Exception):
    """GitHub does not show the job as running here, or did not answer: asked again, and refused in the end."""


def get(url: str) -> dict:
    """One public answer of api.github.com: no credential, no proxy, no redirect elsewhere."""
    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Stay)
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "ci-runner-admission",
                                                   "X-GitHub-Api-Version": "2022-11-28"})
    with opener.open(request, timeout=10) as answer:
        body = answer.read(MOST_BYTES + 1)
    if len(body) > MOST_BYTES:
        raise Refused("GitHub's answer is too long")
    return json.loads(body)


def judge(policy: dict, reported: dict, run: dict, jobs: list[dict], branch: dict) -> str:
    """The admitted job's description, or Refused. ``reported`` is the runner's; the rest is GitHub's record."""
    def need(fact: bool, words: str) -> None:
        if not fact:
            raise Refused(words)

    need(run["id"] == int(reported["GITHUB_RUN_ID"]), "GitHub answered about another run")
    need(run["repository"]["id"] == policy["repository_id"], "the run is another repository's")
    need((run["head_repository"] or {}).get("id") == policy["repository_id"], "the run's code is from a fork")
    need(run["path"].split("@")[0] in policy["workflows"], f"workflow {run['path']} is not built here")
    need(run["event"] in policy["events"], f"a run started by {run['event']} is not built here")
    need(re.fullmatch(policy["branches"], run["head_branch"] or "") is not None,
         f"{run['head_branch']} is not a release branch")
    # A tag's run carries the tag's name as its branch. The runner's report must say branch, and GitHub must have it.
    need(reported["GITHUB_REF"] == f"refs/heads/{run['head_branch']}", "the run is not a branch's")
    need(branch["ref"] == f"refs/heads/{run['head_branch']}", "GitHub has no such branch")
    need(run["head_sha"] == reported["GITHUB_SHA"], "the run is another commit's")
    here = [job for job in jobs if job.get("runner_id") == policy["runner_id"] and job["status"] == "in_progress"]
    if not here:
        raise NotYet("GitHub shows no running job of this run on this runner")
    need(len(here) == 1, f"GitHub shows {len(here)} running jobs of this run on this runner")
    job = here[0]
    need(job["run_id"] == run["id"] and job["run_attempt"] == run["run_attempt"], "the job is another attempt's")
    need(job["head_sha"] == run["head_sha"], "the job is another commit's")
    need(job["name"] in policy["jobs"], f"job {job['name']!r} is not built here")
    return f"{job['name']} of run {run['id']}/{run['run_attempt']}, {run['head_branch']} at {run['head_sha']}"


def admit(policy: dict, reported: dict, read=get, pause=time.sleep) -> str:
    run_id = reported.get("GITHUB_RUN_ID", "")
    if not re.fullmatch(r"[0-9]{1,20}", run_id):
        raise Refused("the runner reports no run")
    api = f"https://api.github.com/repositories/{policy['repository_id']}"
    for attempt in range(ATTEMPTS):
        try:
            run = read(f"{api}/actions/runs/{run_id}")
            listing = read(f"{api}/actions/runs/{run_id}/attempts/{int(run['run_attempt'])}/jobs?per_page=100")
            if listing["total_count"] > 100:
                raise Refused("the run has more jobs than are read here")
            name = run["head_branch"] or ""
            if not re.fullmatch(policy["branches"], name):
                raise Refused(f"{name} is not a release branch")
            return judge(policy, reported, run, listing["jobs"], read(f"{api}/git/ref/heads/{name}"))
        except (NotYet, OSError):       # an HTTP error, too, is an OSError
            if attempt == ATTEMPTS - 1:
                raise
            pause(PAUSE_SECONDS)
    raise Refused("no answer")


def main() -> int:
    try:
        with open(CONFIG, encoding="utf-8") as handle:
            policy = json.load(handle)
        print("Admitted: " + admit(policy, dict(os.environ)))
        return 0
    except Exception as error:
        print(f"::error::Not admitted. {type(error).__name__}: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
