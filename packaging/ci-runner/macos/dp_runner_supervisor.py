#!/usr/bin/python3 -I
"""The self-hosted Mac build runner's supervisor: one job at a time, and a verified clean account before each.

Run by launchd as root (net.downloadpulse.ci-runner.plist); it, its configuration and everything it starts are
root's and not writable by the runner account. It repeats:

  1. clean:   with no runner alive, end every process of the runner account and its launchd domain, destroy its home
              (a disk image made for one job), and remove what the account owns in the other places it can write
              (config.json, "places"), its crontab and its at jobs;
  2. verify:  look again. Anything of the account's still there is a failure, and so is a folder macOS hides even
              from root, unless the account is shown to have no use of it either;
  3. admit:   make an empty home, start the runner for one job (Runner.Listener run --once) as the account, and wait
              for it to end.

A failure to clean or verify, or a runner not set up to ask admit.sh, writes the quarantine marker (root's) and starts
nothing more: the runner stays offline until an administrator has looked and `clear` has cleaned and verified again.
The marker outlives a restart. If this program itself fails, launchd starts it again, from the first step. Nothing here
takes a file, a name or an exit code of the account as an instruction.

    dp_runner_supervisor.py run     the service
    dp_runner_supervisor.py check   verify only; changes nothing (exit 0: clean)
    dp_runner_supervisor.py clear   clean, verify, and lift the quarantine only if both succeeded

Written for macOS's own /usr/bin/python3 (3.9). README.md beside this file has the design and its limits.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import plistlib
import pwd
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

CONFIG = Path("/usr/local/dp-runner-supervisor/config.json")
KILL_PASSES = 10          # bounded: an account that keeps starting processes is a failure, not a wait
KILL_PAUSE_SECONDS = 0.5
RESTART_PAUSE_SECONDS = 30
DETACH_TRIES, DETACH_PAUSE_SECONDS = 5, 2
WATCH_SECONDS = 1
HOOKS = "ACTIONS_RUNNER_HOOK_"
LOCKS = stat.UF_IMMUTABLE | stat.UF_APPEND | stat.UF_NOUNLINK
DENIED, GONE = (errno.EPERM, errno.EACCES), errno.ENOENT
# Asked as the account, of folders root may not look into: what could a job do there? Prints {path: [error or 0, ...]}.
ASK = """
import json, os, sys
def tried(act):
    try: act()
    except OSError as error: return error.errno
    return 0
def made(path):
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)); tried(lambda: os.unlink(path))
def folder(path):
    os.mkdir(path); tried(lambda: os.rmdir(path))
name = "/dp-ask-" + os.urandom(8).hex()
print(json.dumps({path: [tried(lambda: os.listdir(path)), tried(lambda: made(path + name)), tried(lambda: folder(path + name))]
                  for path in json.load(sys.stdin)}))
"""


class Unclean(Exception):
    """The account could not be cleaned, or could not be shown to be clean."""


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), plain(message), flush=True)


def plain(message: str) -> str:
    """A file's name is the account's to choose: no line break or other control character of it reaches a log."""
    return "".join(letter if letter.isprintable() else "?" for letter in message)


def roots_alone(path: Path) -> None:
    """Refused unless only root can have written the file or put it there."""
    for part in (path, *path.parents):
        facts = os.lstat(part)
        if facts.st_uid != 0 or stat.S_ISLNK(facts.st_mode) or facts.st_mode & 0o022:
            raise Unclean(f"{part} is not root's alone")


def load_config(path: Path) -> dict:
    roots_alone(path)
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config["uid"], int) or config["uid"] < 500:
        raise Unclean("the configured account is not an ordinary one")
    record = pwd.getpwuid(config["uid"])
    if record.pw_name != config["account"]:
        raise Unclean(f"user {config['uid']} is not {config['account']}")
    if record.pw_dir != config["record_home"]:
        raise Unclean(f"the account's home on record is {record.pw_dir}, not {config['record_home']}")
    return config


def guarded(config: dict) -> None:
    """The runner will ask admit.sh, and nothing else, before a job. A hook that is missing is no refusal to the runner."""
    settings, hook = Path(config["runner_folder"]) / ".env", Path(config["admit"])
    roots_alone(settings)
    roots_alone(hook)
    if not os.stat(hook).st_mode & 0o005 == 0o005:
        raise Unclean(f"{hook} cannot be run by the account")
    named = [line for line in settings.read_text(encoding="utf-8").splitlines() if HOOKS in line]
    if named != [f"{HOOKS}JOB_STARTED={hook}"]:
        raise Unclean(f"{settings} does not name {hook} as its one hook")


# -- what the account has running --------------------------------------------------------------------------------

def table(columns: str) -> list[list[int]]:
    answer = subprocess.run(["/bin/ps", "-axo", columns], capture_output=True, text=True)
    if answer.returncode != 0 or not answer.stdout.strip():
        raise Unclean("the process list could not be read")
    return [[int(value) for value in line.split()] for line in answer.stdout.splitlines()]


def processes(uid: int) -> list[int]:
    """Every process whose real or effective user is the account."""
    return [pid for pid, effective, real in table("pid=,uid=,ruid=") if uid in (effective, real)]


def children(parent: int) -> list[int]:
    return [pid for pid, of in table("pid=,ppid=") if of == parent]


def end_processes(uid: int) -> None:
    for _ in range(KILL_PASSES):
        # The account's launchd domains first: what they keep alive would only come back.
        for domain in (f"user/{uid}", f"gui/{uid}"):
            subprocess.run(["/bin/launchctl", "bootout", domain], capture_output=True)
        left = processes(uid)
        if not left:
            return
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(KILL_PAUSE_SECONDS)
    raise Unclean(f"processes of the account keep running: {processes(uid)}")


# -- what the account has left ----------------------------------------------------------------------------------

def entries(place: dict, uid: int, hidden: list[str] | None = None, sealed: list[str] | None = None) -> list[tuple[str, bool, bool]]:
    """(path, is a folder, stays) of everything the account owns within one place and the place itself, deepest first.

    Never through a link, never onto another volume. "keep" is how many levels of folders at the top stay (the
    place itself is 0); so does a folder macOS itself protects from deletion, by a flag only root can set. A place
    that does not exist holds nothing. What macOS lets nobody read goes on the list ``hidden``, for usable() to judge;
    without that list it is a failure, and so is an entry in a folder of the account whose very owner cannot be read,
    unless its name is ``sealed`` (config.json: macOS's own). So is another user's entry in a folder of the account: only the account can have
    put it there (a hard link keeps its file's owner), a build may read it, and it is not ours to delete."""
    top, keep = place["path"], place.get("keep", 0)
    try:
        facts = os.lstat(top)
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(facts.st_mode):
        raise Unclean(f"{top} is not a folder")
    found, volume = [], facts.st_dev
    its_own = facts.st_uid == uid

    def unseen(path: str, error: OSError) -> bool:
        if hidden is None or error.errno not in DENIED:
            raise error
        hidden.append(path)
        return False

    def look(folder: str, depth: int, its_own: bool) -> bool:
        """False: the folder is hidden. Nobody can remove it either."""
        try:
            listing = os.scandir(folder)
        except PermissionError as error:
            return unseen(folder, error)
        with listing:
            for entry in listing:
                try:
                    try:
                        facts = entry.stat(follow_symlinks=False)
                    except PermissionError as error:
                        if its_own and entry.name not in (sealed or []):
                            raise Unclean(f"nobody may see what this is, in the account's folder: {entry.path}") from error
                        unseen(entry.path, error)
                        continue
                    inside = stat.S_ISDIR(facts.st_mode)
                    if its_own and facts.st_uid != uid:
                        raise Unclean(f"another user's entry in the account's folder: {entry.path}")
                    if facts.st_dev != volume:        # another user's mounted volume: not the account's to use
                        if facts.st_uid == uid:
                            raise Unclean(f"a volume of the account is mounted at {entry.path}")
                        continue
                    if inside and not look(entry.path, depth + 1, facts.st_uid == uid):
                        continue
                except FileNotFoundError:             # another user's file, gone meanwhile: nothing is left of it
                    continue
                if facts.st_uid == uid:
                    kept = depth + 1 <= keep or getattr(facts, "st_flags", 0) & stat.SF_NOUNLINK
                    found.append((entry.path, inside, inside and bool(kept)))
        return True

    try:
        look(top, 0, its_own)
    except OSError as error:
        raise Unclean(f"{top} could not be read: {error}") from error
    return found + ([(top, True, True)] if its_own else [])


def owned(place: dict, uid: int, hidden: list[str] | None = None, sealed: list[str] | None = None) -> list[tuple[str, bool]]:
    """What must go: every entry that does not stay."""
    return [(path, folder) for path, folder, stays in entries(place, uid, hidden, sealed) if not stays]


def empty(facts: os.stat_result) -> bool:
    """An empty folder by APFS's own count, which can be read where the names cannot."""
    return facts.st_nlink == 2 and facts.st_size == 64


def usable(config: dict, hidden: list[str]) -> list[str]:
    """The hidden folders where a job may have left something. None are, if the account can neither list them nor
    make anything there; one it can use, or that is its own, must be empty. The account has no process alive but this one."""
    if not hidden:
        return []
    asked = subprocess.run([sys.executable, "-I", "-c", ASK], input=json.dumps(hidden), capture_output=True, text=True, cwd="/",
                           env={"PATH": "/usr/bin:/bin"}, timeout=120, **identity(config))
    if asked.returncode != 0:
        raise Unclean(f"the hidden folders could not be asked about: {asked.stderr[-200:]}")
    answers, left = json.loads(asked.stdout), []
    for path in hidden:
        closed = all(answer in (*DENIED, GONE) for answer in answers[path])
        try:
            facts = os.lstat(path)
        except FileNotFoundError:
            continue
        except PermissionError:
            facts = None
        if not closed and (facts is None or not empty(facts)) or facts is not None and facts.st_uid == config["uid"] and not empty(facts):
            left.append(f"{path} (hidden)")
    return left


def unlock(place: dict, uid: int, hidden: list[str] | None = None, sealed: list[str] | None = None) -> None:
    """The account may have locked its files and folders against deletion; a locked folder protects what is in it.
    Only those locks are lifted: other flags are macOS's own, also on folders that stay."""
    if hasattr(os, "lchflags"):
        for path, _folder, _stays in reversed(entries(place, uid, hidden, sealed)):
            flags = os.lstat(path).st_flags
            if flags & LOCKS:
                os.lchflags(path, flags & ~LOCKS)


def remove(path: str, folder: bool) -> None:
    if folder:
        os.rmdir(path)                # never recursive: another account's file inside is not ours to delete
    else:
        os.unlink(path)


def scheduled(config: dict) -> list[str]:
    """The account's crontab and at jobs, by owner or by name."""
    left = [path for path in [os.path.join(config["cron_tabs"], config["account"])] if os.path.lexists(path)]
    return left + [path for place in config["at_folders"] for path, _folder in owned({"path": place}, config["uid"])]


def mounts(account: str) -> list[str]:
    answer = subprocess.run(["/sbin/mount"], capture_output=True, text=True)
    if answer.returncode != 0:
        raise Unclean("the mounted volumes could not be read")
    return [line.split(" on ", 1)[1].rsplit(" (", 1)[0] for line in answer.stdout.splitlines()
            if f"mounted by {account}" in line]


def identity(config: dict) -> dict:
    """The account with the groups a login gives it, and no other."""
    return {"user": config["uid"], "group": config["gid"], "extra_groups": os.getgrouplist(config["account"], config["gid"])}


# -- the account's home: a disk image for one job -------------------------------------------------------------------

def attached(config: dict) -> list[str]:
    """The devices of the home's image. A volume can be unmounted and its image still be there to mount again."""
    ran = subprocess.run(["/usr/bin/hdiutil", "info", "-plist"], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    if ran.returncode != 0:
        raise Unclean("the attached disk images could not be read")
    image, devices = os.path.realpath(config["home_image"]), []
    for one in plistlib.loads(ran.stdout)["images"]:
        if os.path.realpath(one.get("image-path", "")) == image:
            names = [entity["dev-entry"] for entity in one.get("system-entities", []) if "dev-entry" in entity]
            if not names:
                raise Unclean("the last job's home is attached without a device")
            devices.append(min(names, key=lambda name: (len(name), name)))
    return devices


def disk(*arguments: str) -> None:
    ran = subprocess.run(["/usr/bin/hdiutil", *arguments], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if ran.returncode != 0:
        raise Unclean(f"hdiutil {arguments[0]}: {ran.stderr.strip()[-200:]}")


def destroy_home(config: dict) -> None:
    """Both paths are root's to choose and lie in root's folders; the account can only have mounted more on top."""
    volume, image = config["home_volume"], config["home_image"]
    for attempt in range(DETACH_TRIES):
        there = attached(config) or [volume] * os.path.ismount(volume)
        if not there:
            break
        if attempt:
            time.sleep(DETACH_PAUSE_SECONDS)              # "busy" passes
        for one in there:
            try:
                disk("detach", "-force", one)
            except (Unclean, subprocess.TimeoutExpired) as error:
                log(f"not yet: {error}")
    if attached(config) or os.path.ismount(volume):
        raise Unclean("the last job's home could not be detached")
    if os.path.lexists(image):
        os.unlink(image)
    # What is left is the mount point. Nobody but root enters it, so without its image the account has no home.
    if not os.path.lexists(volume):
        os.mkdir(volume, 0o700)
    if not stat.S_ISDIR(os.lstat(volume).st_mode):
        raise Unclean(f"{volume} is not a folder")
    os.chown(volume, 0, 0)
    os.chmod(volume, 0o700)
    if os.listdir(volume):
        raise Unclean(f"{volume} is not empty without its image")


def closed(folder: str) -> bool:
    if not os.path.lexists(folder):
        return True
    facts = os.lstat(folder)
    return stat.S_ISDIR(facts.st_mode) and facts.st_uid == 0 and not facts.st_mode & 0o077


def make_home(config: dict) -> None:
    """The job learns of this home from HOME alone. macOS lets no service mount anything on the home an account's
    record names, and once refused a mount above it, so the record names another. That one does not exist, in a folder
    only root can enter: macOS gives a home that exists back to its account, at the account's first process after a boot."""
    volume, image = config["home_volume"], config["home_image"]
    disk("create", "-size", f"{config['home_gigabytes']}g", "-type", "SPARSE", "-fs", "APFS", "-volname", config["account"], image)
    os.chmod(image, 0o600)
    disk("attach", "-nobrowse", "-owners", "on", "-mountpoint", volume, image)
    if not os.path.ismount(volume):
        raise Unclean("the new home is not mounted")
    os.chown(volume, 0, 0)
    os.chmod(volume, 0o755)
    for folder in (config["home"], config["work"]):
        os.mkdir(folder, 0o700)
        os.chown(folder, config["uid"], config["gid"])
    if not os.path.ismount(volume):
        raise Unclean("the new home did not stay mounted")


def clean(config: dict) -> None:
    uid = config["uid"]
    # As the account, never as root: a volume's name is the account's to choose, and could name another user's.
    for volume in mounts(config["account"]):
        try:
            subprocess.run(["/usr/bin/hdiutil", "detach", "-force", volume], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, **identity(config))
        except subprocess.TimeoutExpired:
            pass                                          # still there: verify says so
    end_processes(uid)
    destroy_home(config)
    for path in scheduled(config):
        remove(path, False)
    for place in config["places"]:
        unlock(place, uid, [], config["sealed"])                            # verify judges what is hidden
        for path, folder in owned(place, uid, [], config["sealed"]):
            try:
                remove(path, folder)
            except OSError as error:
                raise Unclean(f"{path} could not be removed: {error}") from error


def verify(config: dict) -> None:
    """Looks at everything again; the cleaning's own word is not taken."""
    uid = config["uid"]
    left = [f"process {pid}" for pid in processes(uid)]
    left += [f"volume {volume}" for volume in mounts(config["account"])]
    left += scheduled(config)
    if attached(config) or os.path.ismount(config["home_volume"]) or os.path.lexists(config["home_image"]):
        left.append("the last job's home")
    left += [f"{folder} (open to others than root)" for folder in (config["home_volume"], os.path.dirname(config["record_home"]))
             if not closed(folder)]
    if os.path.lexists(config["record_home"]):
        left.append(f"{config['record_home']} (the home on record must not exist)")
    hidden: list[str] = []
    for place in config["places"]:
        left += [path for path, _folder in owned(place, uid, hidden, config["sealed"])]
    left += usable(config, hidden)
    left += [f"process {pid}" for pid in processes(uid)]  # again: none came while the files were looked at
    if left:
        raise Unclean(f"{len(left)} left behind: " + ", ".join(left[:20]))


# -- quarantine -------------------------------------------------------------------------------------------------

def quarantine(config: dict, reason: str) -> None:
    marker = Path(config["quarantine"])
    with open(marker, "a", encoding="utf-8") as handle:
        handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {plain(reason)}\n")
        handle.flush()
        os.fsync(handle.fileno())
    log(f"QUARANTINED, the runner stays offline: {reason}")


def one_job(config: dict) -> int:
    """The runner as the account, for one job, with an environment of root's choosing alone."""
    home = config["home"]
    environment = {"HOME": home, "USER": config["account"], "LOGNAME": config["account"], "PATH": config["path"],
                   "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    runner = None
    try:
        with open(config["runner_log"], "ab") as words:   # never this service's own log: a job could write to it
            runner = subprocess.Popen([*config["runner"], "run", "--once"], cwd=config["runner_folder"], env=environment,
                                      stdin=subprocess.DEVNULL, stdout=words, stderr=words, start_new_session=True,
                                      umask=0o022, **identity(config))
        began = None
        while True:
            try:
                return runner.wait(timeout=WATCH_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            # A runner that is idle has no child; its first one is the job. A job may freeze its runner to stay on
            # past its end, so from then on the time is limited, whatever the runner goes on to show.
            if began is None and children(runner.pid):
                began = time.monotonic()
                log("a job began here")           # README.md, Before a macOS installer is published
            if began is not None and time.monotonic() - began > config["job_minutes"] * 60:
                log("the job is over its time: it is ended")
                return -1
    finally:                                              # also when this service is told to stop
        if runner is not None and runner.poll() is None:
            runner.kill()
            runner.wait()
            end_processes(config["uid"])


def run(config: dict, rounds: int | None = None) -> int:
    """The service. ``rounds`` ends it after that many jobs (the tests')."""
    while rounds is None or rounds > 0:
        if os.path.lexists(config["quarantine"]):
            log("quarantined: nothing is started (see README.md, Recovery)")
            return 0                  # launchd restarts only a failure (KeepAlive/SuccessfulExit)
        try:
            guarded(config)
            clean(config)
            verify(config)
            make_home(config)
        except Exception as error:    # whatever went wrong, the account was not shown to be clean
            quarantine(config, f"{type(error).__name__}: {error}")
            return 0
        log("clean and verified: the runner may take one job")
        code = one_job(config)
        log(f"the runner ended ({code})" + (
            ": ANOTHER SESSION HELD THIS REGISTRATION. After an interrupted runner it may be its own; otherwise a copy is in use"
            if code == 5 else ""))
        if code != 0:
            time.sleep(RESTART_PAUSE_SECONDS)     # GitHub unreachable, or the like; the account is cleaned again
        if rounds is not None:
            rounds -= 1
    return 0


def main(arguments: list[str]) -> int:
    if arguments not in (["run"], ["check"], ["clear"]) or os.geteuid() != 0:
        print(__doc__)
        return 2
    config = load_config(CONFIG)
    if arguments != ["check"]:        # one at a time: never a cleaning under a running job
        held = open(config["lock"], "w", encoding="utf-8")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("the service is at work: stop it first")
            return 1
    if arguments == ["run"]:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # launchd's stop: one_job ends what it started
        return run(config)
    try:
        if arguments == ["clear"]:
            clean(config)
        verify(config)
        if arguments == ["check"]:
            guarded(config)
    except Exception as error:
        log(f"NOT clean: {type(error).__name__}: {error}")
        return 1
    if arguments == ["clear"] and os.path.lexists(config["quarantine"]):
        os.unlink(config["quarantine"])
        log("the quarantine is lifted; start the service to go on")
    log("clean and verified")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
