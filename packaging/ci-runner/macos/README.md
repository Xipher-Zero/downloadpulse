# The self-hosted Mac build runner

Desktop Artifacts builds the macOS application on the project's own Mac, through GitHub's runner under an account
of its own (`dprunner`). The repository is public and belongs to a personal account, so GitHub offers no way to
keep other workflows or branches off that runner (runner groups belong to organisations and enterprises). These
files are what the Mac itself enforces. **They are in effect only once installed there** (Activation).

| File | Runs as | What it does |
|---|---|---|
| `dp_runner_supervisor.py` | root | cleans and verifies the account, starts the runner for one job, repeats; quarantines when that fails |
| `config.json` | | the account, the places it can write, the job's time |
| `net.downloadpulse.ci-runner.plist` | | the supervisor's launchd service |
| `admit.sh`, `dp_runner_admit.py` | the account | the runner's job-started hook: admits a job, or ends the runner before the job's first step |
| `admission.json` | | the repository, runner, workflow, job, events and branches admitted |
| `simulate.py` | | the supervisor against a hostile account, in a Linux container (not installed) |

## What it holds

- **One job, one clean account.** The runner is started with `--once`. Before each start, with no runner alive, root
  ends every process of the account and its launchd domain, and removes what the account owns in every place
  `config.json` lists. A crontab or at job of the account cannot be there (both tools refuse it) and macOS lets no
  service remove one: it quarantines, and `clear` from an administrator's terminal removes it. Then it looks again. Whatever is left is a failure; so is
  another user's file in a folder of the account.
- **A home for one job.** The account's home, with its work folder, is a disk image that root makes before the job and
  destroys after it. macOS protects some folders of a home even from root, so a home cannot be emptied reliably.
  The image is mounted at `/usr/local/dp-runner-job`, and a job learns of its home there from `HOME` alone. The
  account's record names another, `/Users/dprunner/none`, because macOS lets no service mount anything on the home a
  record names, and once refused a mount above it. That one must not exist, and `/Users/dprunner` is root's alone:
  some time after a boot macOS can give a home that exists back to its account. A program that asks the record finds no home. Without the image
  `/usr/local/dp-runner-job` too is an empty folder only root can enter.
- **What macOS hides from root is not skipped.** An ordinary process of the account is asked whether it can
  list such a folder or make anything in it. If it can do neither, the folder is passed over. One it can use, or that is
  its own, must be empty, by the folder's own count. In a folder of the account, something whose very owner root may
  not read is a failure, except what macOS itself keeps there (`config.json`, "sealed").
- **Failure means offline.** The marker `/var/db/dp-runner-quarantine` is root's and outlives a restart.
- **Only what the account owns is removed.** No link is followed, no other volume entered, no folder removed with
  another account's file in it (that is a failure).
- **Admission rests on GitHub's record.** The hook starts without the job's `env:`. The run number the runner reports
  is only looked up: GitHub's public API must show that run in this repository and not from a fork, of
  `desktop-artifacts.yml`, started by a push or by hand, on a release branch, with its Desktop (macos-arm64) job
  running on this runner's id. No answer refuses. No credential is used.
- **A refusal ends the runner.** The runner itself goes on to steps with `if: always()` after a failed hook, so
  `admit.sh` ends the process that would run them. The supervisor starts no runner whose `.env` lacks this hook.
- **A frozen runner is ended** `job_minutes` after its job began.

## What it does not hold

- **Whoever may push to a release branch may run code on the Mac.** Admission cannot judge the commit.
- **A job can read the runner's registration,** because the runner itself reads it as the same account. It should be
  assumed that a copy could answer for this runner elsewhere while this one is offline, take the job of a release and
  hand over a false application (what is known and what is inferred: `docs/SUPPLY_CHAIN_POLICY.md` §8). Cleaning this
  Mac does not end that; registering the runner again does, and is done after any suspicion. Only a registration for a
  single job (`config.sh --ephemeral`) would remove it. It is not used: an administrator would have to register the
  runner for every build, or a GitHub credential that can would have to be kept somewhere.
- **GitHub's job debugger** pauses a job before its first step, this hook included, and takes commands. Turning it on takes
  write access to Actions, and GitHub decides whether it does. Asked for on 2026-12-25, it was not turned on
  (`docs/SUPPLY_CHAIN_POLICY.md` §8).
- **Within one job** the build trusts its dependencies, as everywhere (they are pinned: `docs/SUPPLY_CHAIN_POLICY.md`).
- Not looked at: folders macOS itself protects from deletion (their content is), permissions and attributes of the folders that stay, shared memory, a disk image that
  is attached but not mounted, and launchd's list of what the account has disabled. Nor links to other users' files in folders
  everyone shares, such as `/private/tmp`; folders a job made where `config.json` says a folder may stay; what macOS
  itself keeps for the account and seals; and a folder the account can use inside one it can neither list nor add to.
  No way from these into a build is known.
- A flaw in macOS that gives the account root ends all of this.
- The runner's own logs of past jobs go with each cleaning; GitHub keeps the jobs' logs.

## Before a macOS installer is published

GitHub's record names the runner a job ran on by its registration, so it cannot tell this Mac from a copy of it. The
supervisor's log can: `/var/log/dp-runner-supervisor.log` is root's and has the time each job began and ended here.
Compare it with the start and end GitHub shows for the Desktop (macos-arm64) job of that run. No matching entry
means the job ran elsewhere: do not publish it, and register the runner again. So does `ANOTHER SESSION HELD THIS
REGISTRATION` without an interruption that explains it. The log carries no run number, so the times must agree to
within a minute at both ends. This finds a false build after the fact; it does not prevent one.

## Activation

Needs an administrator of the Mac and the operator's approval, with no job running or queued. Everything installed is
root's (`root:wheel`, 0755 or 0644). The order matters: the service's plist comes last, because launchd starts what is
in `/Library/LaunchDaemons` at the next boot. Until then the runner is offline, also after a restart of the Mac.

1. Stop the present service and move its plist, with copies of `.env` and `.path`, to a folder of root's (0700).
2. Install the two programs, `admit.sh`, `config.json` and `admission.json` in `/usr/local/dp-runner-supervisor/`.
   Search the whole data volume for what the account owns and can write, and add what `config.json` lacks.
3. Look before anything is removed: `dp_runner_supervisor.py check` changes nothing and names what is left. Empty the
   old home by hand, once, make the folder root's (0700), and name `/Users/dprunner/none` in
   the record (`dscl . -create /Users/dprunner NFSHomeDirectory /Users/dprunner/none`); each job has its own home. Then `clear`, also once from launchd, because macOS hides
   more from a service than from an administrator's terminal.
4. Register the runner again, so that no registration an earlier job could have read still counts. Its new id goes in
   `admission.json`. The three registration files are root's, readable by the account's own group and nobody else.
5. In the runner's `.env`, `ACTIONS_RUNNER_HOOK_JOB_STARTED=/usr/local/dp-runner-supervisor/admit.sh` is the only
   hook. Add the account to `/private/var/at/cron.deny` and `at.deny`. `check` now passes.
6. Install the plist and load the service.
7. Prove it on the Mac before relying on it. Above all: a job outside the policy **with a step `if: always()`** runs
   no step at all (an ordinary step would be skipped even without this protection); a release branch's build is
   admitted, passes and leaves nothing; leftovers made by hand are gone before the next start; a hard link to root's
   file in the account's temporary folder quarantines, and that outlives a restart.

**Back** ends with the runner stopped. Loading the old service again brings its lesser protection back and is a
decision of its own, never made while the quarantine marker exists.

## Registering again

After any suspicion, with no job running: stop the service, `clear`, then
`config.sh remove` and `config.sh` as in Activation, step 4. Set the owner and mode of the three registration files,
delete the logs root's `config.sh` left in `_diag`, put the new id in `admission.json`, see that `.env` still names only
`admit.sh`, `check`, and load the service.

## Recovery

Read the marker and `/var/log/dp-runner-supervisor.log`. Find out why before cleaning: what is left may be evidence.
Another user's file in a folder of the account is removed by hand, once it is understood. Then stop the service if it is
loaded, `dp_runner_supervisor.py clear`, and load it again. Never delete the marker by hand.

## Changing it

`backend/tests/test_ci_runner_macos_contract.py` holds the admission rules to the workflow. After a change to the
supervisor, run `simulate.py` as its first lines say. A new release line needs nothing here: the branches are a pattern.
