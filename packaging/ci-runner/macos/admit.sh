#!/bin/bash
# ACTIONS_RUNNER_HOOK_JOB_STARTED: the check (dp_runner_admit.py), and what makes a refusal hold.
#
# A failing hook alone does not: the runner marks the job failed and goes on to every step whose `if:` is always() or
# failure() (StepsRunner.cs, 2.338.2). So unless the check said yes, this ends the process that would run
# them: its parent, the runner's Worker. The Listener then reports the job as failed.
refuse() {
  set +e           # the runner starts this with -e: nothing that fails here may skip the kill
  trap '' INT TERM HUP
  echo "::error::This Mac does not run this job. Its runner is ended before the first step."
  sleep 3          # for the words above to reach GitHub; no step runs while this does
  kill -KILL "$PPID"
  exit 1
}
trap refuse INT TERM HUP
/usr/bin/env -i PATH=/usr/bin:/bin GITHUB_RUN_ID="${GITHUB_RUN_ID:-}" GITHUB_REF="${GITHUB_REF:-}" \
  GITHUB_SHA="${GITHUB_SHA:-}" /usr/bin/python3 -I /usr/local/dp-runner-supervisor/dp_runner_admit.py || refuse
exit 0
