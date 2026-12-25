#!/usr/bin/env python3
"""The supervisor against a hostile account, in a throwaway Linux container: real root, a real second account, real
processes and files. macOS's own parts are stand-ins (launchctl, mount, hdiutil, ps, hidden folders), so this proves the
supervisor's decisions, never macOS's behaviour: README.md, Activation, has what only the Mac can show.

    podman run --rm --network none -v "$PWD:/s:ro,Z" <python image> python3 /s/simulate.py [old-hook.sh]

With the hook the supervisor replaces as its argument, the same hostile job is also left to that hook.
"""
import importlib.util
import fcntl
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("supervisor", HERE / "dp_runner_supervisor.py")
supervisor = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(supervisor)
supervisor.WATCH_SECONDS, supervisor.RESTART_PAUSE_SECONDS, supervisor.KILL_PAUSE_SECONDS = 0.2, 0, 0.05
supervisor.DETACH_PAUSE_SECONDS = 0.05
UID, ROOT = 502, Path("/sim")

# The home's image: hdiutil's stand-in marks it mounted. A folder on HIDDEN answers root as macOS's protected ones do.
os.path.ismount = lambda path: str(path) == "/sim/job" and os.path.exists("/home-mounted")
HIDDEN, scandir = [], os.scandir
HDIUTIL = """#!/bin/sh
echo "$(id -u) $1 $*" >> /detached
case "$1" in
info) if [ -e /home-attached ]; then cat /info-one; else cat /info-none; fi;;
create) for image; do :; done; : > "$image";;
attach) [ -e /sim/home.img ] || exit 1; : > /home-mounted; : > /home-attached; rm -rf /sim/job; mkdir /sim/job;;
detach) if [ "$3" = /dev/disk7 ]; then [ -e /stuck-home ] && exit 1; [ -e /busy-once ] && { rm /busy-once; exit 1; }
        rm -rf /sim/job; mkdir /sim/job; rm -f /home-mounted /home-attached
        else [ -e /stuck ] || : > /mounts; fi;;
esac
"""


def hiding(folder):
    if str(folder) in HIDDEN:
        raise PermissionError(1, "Operation not permitted", str(folder))
    return scandir(folder)


os.scandir = hiding
supervisor.empty = lambda facts: not any(os.listdir(path) for path in HIDDEN if os.lstat(path).st_ino == facts.st_ino)

PS = '''#!/usr/bin/env python3
import os, sys
rows = {}
for p in filter(str.isdigit, os.listdir("/proc")):
    try:
        t = dict(l.split(":", 1) for l in open(f"/proc/{p}/status").read().splitlines() if ":" in l)
        c = open(f"/proc/{p}/cmdline").read().replace(chr(0), " ")
    except OSError: continue
    if t["State"].split()[0] != "Z": rows[p] = dict(pid=p, ppid=t["PPid"].strip(), ruid=t["Uid"].split()[0], uid=t["Uid"].split()[1], command=c)
a = sys.argv[1:]
want = [f.rstrip("=") for f in a[a.index("-axo") + 1 if "-axo" in a else a.index("-o") + 1].split(",")]
for p, r in rows.items():
    if "-p" in a and p != a[a.index("-p") + 1]: continue
    if "-U" in a and r["uid"] != "502": continue
    if p != str(os.getpid()): print(*[r[f] for f in want])
'''
JOB = '''
import os, signal, subprocess, sys, time
kind = sys.argv[1]
if "run" not in sys.argv: sys.exit("not asked to run")
open("/sim/started", "a").write(f"{kind} {'--once' in sys.argv}\\n")
if kind == "idle": time.sleep(600)
job = "import os,signal,subprocess,time\\n" + {"hostile": """
for d in ("/sim/tmp", "/sim/shared", "/sim/home", "/sim/caches", "/sim/diag"):
    os.makedirs(d + "/left/deep"); open(d + "/left/deep/file", "w").write("planted")
    os.symlink("/sim/victim", d + "/left/link"); os.symlink("/sim/victim-folder", d + "/left/folder-link")
os.chmod("/sim/tmp/left/deep", 0)
os.makedirs("/sim/folders/ab/cdef/T/x"); open("/sim/tabs/dprunner", "w").write("* * * * * planted"); open("/sim/jobs/a1", "w").write("planted")
subprocess.Popen(["sleep", "601"], start_new_session=True)
""", "foreign": "os.makedirs('/sim/shared/mine', 0o777); os.chmod('/sim/shared/mine', 0o777); time.sleep(.5)",
"frozen": "os.kill(os.getppid(), signal.SIGSTOP); time.sleep(600)"}[kind]
subprocess.run([sys.executable, "-c", job])
'''
results = []


def fact(name: str, holds: bool, more="") -> None:
    results.append(holds)
    print("PASS" if holds else "FAIL", name, more)


def config(kind: str) -> dict:
    return {"account": "dprunner", "uid": UID, "gid": UID, "home": "/sim/job/home", "home_volume": "/sim/job", "record_home": "/sim/record/none", "home_image": "/sim/home.img", "home_gigabytes": 1, "work": "/sim/job/work", "path": "/usr/local/bin:/usr/bin:/bin",
            "runner_folder": "/sim", "runner": [sys.executable, "/sim/runner.py", kind], "runner_log": "/sim/runner.log",
            "job_minutes": 0.02, "sealed": [], "admit": "/sim/admit.sh", "lock": "/sim/lock", "quarantine": "/sim/quarantine", "cron_tabs": "/sim/tabs", "at_folders": ["/sim/jobs"],
            "places": [{"path": "/sim/tmp"}, {"path": "/sim/shared"}, {"path": "/sim/caches"},
                       {"path": "/sim/folders", "keep": 3}, {"path": "/sim/diag"}, {"path": "/sim/absent"}]}


def fresh() -> None:
    subprocess.run(["rm", "-rf", "/sim", "/home-mounted", "/home-attached"], check=True)
    HIDDEN.clear()
    Path("/detached").write_text("")
    for name, mode in (("home", 0o700), ("tmp", 0o1777), ("shared", 0o1777), ("caches", 0o1777), ("tabs", 0o1777), ("jobs", 0o1777),
                       ("folders/ab/cdef/T", 0o755), ("diag", 0o755), ("victim-folder", 0o755), ("tmp/hidden", 0o700)):
        (ROOT / name).mkdir(parents=True)
        (ROOT / name).chmod(mode)
    for name in ("home", "folders/ab/cdef", "folders/ab/cdef/T", "diag"):
        os.chown(ROOT / name, UID, UID)
    (ROOT / "victim").write_text("root's")
    (ROOT / "victim-folder/file").write_text("root's")
    (ROOT / "tmp/another-user").write_text("kept")
    (ROOT / "started").touch()
    (ROOT / "started").chmod(0o666)
    (ROOT / "runner.py").write_text(JOB)
    shutil.copy(HERE / "admit.sh", ROOT / "admit.sh")
    (ROOT / "admit.sh").chmod(0o755)
    (ROOT / ".env").write_text("LANG=C\nACTIONS_RUNNER_HOOK_JOB_STARTED=/sim/admit.sh\n")


def started() -> list[str]:
    return (ROOT / "started").read_text().split("\n")[:-1]


def kept() -> bool:
    return ((ROOT / "victim").read_text(), (ROOT / "victim-folder/file").read_text(), (ROOT / "tmp/another-user").read_text()) == ("root's", "root's", "kept")


def as_account(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], user=UID, group=UID, extra_groups=[], start_new_session=True)


def refused(act) -> str:
    try:
        act()
    except supervisor.Unclean as error:
        return str(error)
    return ""


for path, text in (("/bin/ps", PS), ("/bin/launchctl", "#!/bin/sh\nexit 0\n"), ("/sbin/mount", "#!/bin/sh\ncat /mounts\n"),
                   ("/usr/bin/hdiutil", HDIUTIL)):
    Path(path).unlink(missing_ok=True)
    Path(path).write_text(text)
    Path(path).chmod(0o755)
Path("/info-none").write_bytes(plistlib.dumps({"images": [{"image-path": "/another.dmg", "system-entities": [{"dev-entry": "/dev/disk4"}]}]}))
Path("/info-one").write_bytes(plistlib.dumps({"images": [{"image-path": "/another.dmg", "system-entities": [{"dev-entry": "/dev/disk4"}]},
    {"image-path": "/sim/home.img", "system-entities": [{"dev-entry": "/dev/disk8s1"}, {"dev-entry": "/dev/disk7s1"}, {"dev-entry": "/dev/disk7"}]}]}))
for name in ("/mounts", "/detached"):
    Path(name).write_text("")
    Path(name).chmod(0o666)
subprocess.run(["useradd", "-u", str(UID), "-d", "/sim/record/none", "-s", "/bin/false", "dprunner"], check=True, capture_output=True)

if len(sys.argv) > 1:
    fresh()
    supervisor.make_home(config("hostile"))
    supervisor.one_job(config("hostile"))
    hook = Path(sys.argv[1]).read_text().replace("/Users/dprunner", "/sim/job/home")
    ended = subprocess.run(["bash", "-c", hook, "job-hook.sh", "completed"], user=UID, group=UID, extra_groups=[], capture_output=True, text=True)
    left = [path for place in config("")["places"] for path, _ in supervisor.owned(place, UID)] + supervisor.scheduled(config(""))
    fact("NEGATIVE CONTROL: the replaced hook leaves the job's files and reports success", ended.returncode == 0 and len(left) > 10,
         f"(exit {ended.returncode}, {len(left)} left: {', '.join(sorted({p.split('/')[2] for p in left}))})")
    supervisor.end_processes(UID)

fresh()
supervisor.run(config("hostile"), rounds=2)
fact("a hostile job's files, links, crontab, at job and process are gone before the next job", len(started()) == 2 and
     started() == ["hostile True"] * 2 and not os.path.lexists("/sim/quarantine"), str(started()))
supervisor.clean(config("hostile"))
fact("and after the last", refused(lambda: supervisor.verify(config("hostile"))) == "")
home = os.lstat("/sim/job")
fact("each job had a home of its own; the last is destroyed and nobody but root enters its place",
     Path("/detached").read_text().count("0 create") == 2 and not os.path.exists("/sim/home.img") and os.listdir("/sim/job") == [] and
     (home.st_uid, home.st_mode & 0o777) == (0, 0o700))
fact("what the links pointed at, and another user's file beside them, are untouched", kept())
fact("the account's system folders stay", os.path.isdir("/sim/folders/ab/cdef/T") and not os.path.exists("/sim/folders/ab/cdef/T/x"))

fresh()
supervisor.run(config("foreign"), rounds=1)
(ROOT / "shared/mine/root-file").write_text("not the account's")
supervisor.run(config("foreign"), rounds=1)
fact("a folder that cannot be emptied quarantines; nothing starts", os.path.exists("/sim/quarantine") and len(started()) == 1 and
     (ROOT / "shared/mine/root-file").exists())
supervisor.run(config("foreign"), rounds=1)
fact("the quarantine outlives a restart", len(started()) == 1)
fact("clearing it without the cause gone fails", refused(lambda: supervisor.clean(config(""))) != "")
(ROOT / "shared/mine/root-file").unlink()
supervisor.clean(config(""))
supervisor.verify(config(""))
fact("and succeeds once it is gone", True)

fresh()
respawn = subprocess.Popen([sys.executable, "-c", f"import subprocess\nwhile True: subprocess.run(['sleep','600'],user={UID},group={UID})"])
time.sleep(.3)
supervisor.run(config("hostile"), rounds=1)
fact("processes that keep coming back quarantine; nothing starts", os.path.exists("/sim/quarantine") and started() == [])
respawn.kill()
respawn.wait()
supervisor.end_processes(UID)

fresh()
(ROOT / "folders/ab/cdef/T/x").write_text("")
os.chown(ROOT / "folders/ab/cdef/T/x", UID, UID)
fact("check alone sees what is left and removes nothing", "T/x" in refused(lambda: supervisor.verify(config(""))) and (ROOT / "folders/ab/cdef/T/x").exists())
Path("/mounts").write_text("/dev/disk9 on /Volumes/left (apfs, local, mounted by dprunner)\n")
Path("/stuck").touch()
supervisor.run(config("hostile"), rounds=1)
fact("a volume that stays mounted quarantines", "volume /Volumes/left" in Path("/sim/quarantine").read_text() and started() == [])
Path("/stuck").unlink()
fresh()
supervisor.run(config("hostile"), rounds=1)
fact("one that can be detached does not", len(started()) == 1)
Path("/mounts").write_text("/dev/disk9 on /sim/a\nx on /Volumes/another-users (apfs, local, mounted by dprunner)\n")
fresh()
supervisor.run(config("hostile"), rounds=1)
fact("no volume is ever detached as root, whatever name the job gave one",
     all(line.startswith(f"{UID} ") or line.endswith("detach -force /dev/disk7") for line in Path("/detached").read_text().splitlines() if " detach " in line))

fresh()
supervisor.run(config("hostile"), rounds=1)
Path("/stuck-home").touch()
supervisor.run(config("hostile"), rounds=1)
fact("a home that cannot be taken away quarantines", len(started()) == 1 and "home could not be detached" in Path("/sim/quarantine").read_text())
Path("/stuck-home").unlink()
fresh()
supervisor.run(config("hostile"), rounds=1)
Path("/home-mounted").unlink()
fact("a home that is unmounted but still attached is not taken for destroyed", "home" in refused(lambda: supervisor.verify(config(""))))
Path("/busy-once").touch()
supervisor.run(config("hostile"), rounds=1)
fact("it is detached by its device, a busy one at the second try", len(started()) == 2 and
     Path("/detached").read_text().count("detach -force /dev/disk7") == 2)
fresh()
(ROOT / "record").mkdir()
os.chown(ROOT / "record", UID, UID)
supervisor.run(config("hostile"), rounds=1)
fact("a home on record that the account could reach quarantines", started() == [] and "/sim/record (open" in Path("/sim/quarantine").read_text())
fresh()
(ROOT / "record/none").mkdir(parents=True)
(ROOT / "record").chmod(0o700)
supervisor.run(config("hostile"), rounds=1)
fact("a home on record that exists quarantines", started() == [] and "must not exist" in Path("/sim/quarantine").read_text())
(ROOT / "record/none").rmdir()
Path("/sim/quarantine").unlink()
supervisor.run(config("hostile"), rounds=1)
fact("its closed folder alone does not", len(started()) == 1)
for name, owner, mode, inside, starts in (("closed to the account", 0, 0o700, True, True), ("the account can fill, empty", 0, 0o777, False, True),
                                          ("the account can fill, not empty", 0, 0o777, True, False), ("of the account, not empty", UID, 0, True, False),
                                          ("of the account, empty", UID, 0o700, False, True)):
    fresh()
    HIDDEN.append("/sim/tmp/hidden")
    if inside:
        (ROOT / "tmp/hidden/planted").write_text("")
    (ROOT / "tmp/hidden").chmod(mode)
    os.chown(ROOT / "tmp/hidden", owner, 0)
    supervisor.run(config("hostile"), rounds=1)
    fact(f"a hidden folder {name}: {'starts' if starts else 'quarantines'}", (len(started()) == 1) == starts == (not os.path.exists("/sim/quarantine")) and
         os.listdir("/sim/tmp/hidden") == (["planted"] if inside else []))

fresh()
os.link(ROOT / "victim", ROOT / "folders/ab/cdef/T/.zshenv")
supervisor.run(config("hostile"), rounds=1)
fact("another user's file linked into a folder of the account quarantines, and is not touched", ".zshenv" in Path("/sim/quarantine").read_text() and
     started() == [] and (ROOT / "folders/ab/cdef/T/.zshenv").exists() and kept())

for name, spoil in (("without the hook", lambda: (ROOT / ".env").write_text("LANG=C\n")),
                    ("with a second hook", lambda: (ROOT / ".env").open("a").write("ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/x\n")),
                    ("whose settings others can write", lambda: (ROOT / ".env").chmod(0o666)),
                    ("whose hook is missing", lambda: (ROOT / "admit.sh").unlink()),
                    ("whose hook cannot be run", lambda: (ROOT / "admit.sh").chmod(0o700))):
    fresh()
    spoil()
    supervisor.run(config("hostile"), rounds=1)
    fact(f"a runner {name} is not started", os.path.exists("/sim/quarantine") and started() == [])

# The runner's Worker goes on to `if: always()` steps after a failed hook: the stand-in does too.
fresh()
Path("/usr/local/dp-runner-supervisor").mkdir(parents=True, exist_ok=True)
if not Path("/usr/bin/python3").exists():
    Path("/usr/bin/python3").symlink_to(sys.executable)
for answer, runs in ((0, True), (1, False), (None, False)):
    check = Path("/usr/local/dp-runner-supervisor/dp_runner_admit.py")
    check.unlink(missing_ok=True)
    if answer is not None:
        check.write_text(f"raise SystemExit({answer})")
    (ROOT / "started").write_text("")
    worker = as_account("import subprocess; subprocess.run(['bash', '-e', '/sim/admit.sh']); open('/sim/started', 'a').write('always step\\n')")
    ended = worker.wait(20)
    fact(f"the check {'answers ' + str(answer) if answer is not None else 'is missing'}: an always() step {'runs' if runs else 'does not run'}",
         (started() == ["always step"]) == runs and ended == (0 if runs else -signal.SIGKILL), f"(worker {ended})")

fresh()
listing = Path("/bin/ps").read_text()
Path("/bin/ps").write_text("#!/bin/sh\nexit 1\n")
supervisor.run(config("hostile"), rounds=1)
fact("an unreadable process list quarantines", os.path.exists("/sim/quarantine") and started() == [])
Path("/bin/ps").write_text(listing)

fresh()
began = time.time()
supervisor.run(config("frozen"), rounds=1)
fact("a job that freezes its runner is ended at its time", 1 < time.time() - began < 20 and supervisor.processes(UID) == [], f"({time.time() - began:.1f}s)")

fresh()
code = f"import os,sys,signal,importlib.util as u;sys.dont_write_bytecode=True;s=u.spec_from_file_location('s','{HERE}/dp_runner_supervisor.py');m=u.module_from_spec(s);s.loader.exec_module(m);signal.signal(signal.SIGTERM,lambda *_:sys.exit(0));os.path.ismount=lambda p:str(p)=='/sim/job' and os.path.exists('/home-mounted');m.run({config('idle')!r})"
service = subprocess.Popen([sys.executable, "-c", code])
for _ in range(100):
    if started():
        break
    time.sleep(.1)
service.send_signal(signal.SIGTERM)
fact("stopping the service stops the runner", service.wait(20) == 0 and started() == ["idle True"] and supervisor.processes(UID) == [])

Path("/etc/dp.json").write_text(json.dumps(config("")))
fact("root's own configuration is read", supervisor.load_config(Path("/etc/dp.json"))["uid"] == UID)
supervisor.CONFIG = Path("/etc/dp.json")
with open("/sim/lock", "w") as service_at_work:
    fcntl.flock(service_at_work, fcntl.LOCK_EX)
    fact("clear is refused while the service is at work", supervisor.main(["clear"]) == 1)
fact("and done when it is not", supervisor.main(["clear"]) == 0)
Path("/etc/dp.json").write_text(json.dumps({**config(""), "account": "root"}))
fact("a user number that is not the account's is refused", "is not root" in refused(lambda: supervisor.load_config(Path("/etc/dp.json"))))
Path("/etc/dp.json").write_text(json.dumps({**config(""), "record_home": "/elsewhere"}))
fact("an account whose record names another home is refused", "the account's home on record is" in refused(lambda: supervisor.load_config(Path("/etc/dp.json"))))
Path("/etc/dp.json").chmod(0o666)
fact("a configuration others can write is refused", "not root's alone" in refused(lambda: supervisor.load_config(Path("/etc/dp.json"))))
print(f"{sum(results)} of {len(results)}")
sys.exit(0 if all(results) else 1)
