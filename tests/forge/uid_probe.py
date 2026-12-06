"""Runs as root inside the forge image, as the wrapper does (same container flags, `--init` for PID 1), and
drives the wrapper's own isolation code against `uid_agent.py`. Prints one JSON report; test_forge_uid.py
holds the assertions."""

import json
import os
import shutil
import sys
import time
from pathlib import Path

from fri_forge import isolation
from fri_forge.gitpolicy import git

UID = int(os.environ["FORGE_AGENT_UID"])
CANARY = os.environ["FORGE_BEARER"]
base = Path("/work/job")
tree = base / "tree"
tree.mkdir(parents=True)
git(tree, "init", "-q")
(tree / "a.py").write_text("x = 1\n")
git(tree, "add", "-A")
git(tree, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "t")


head = git(tree, "rev-parse", "HEAD")
HEAD_OBJECT = f".git/objects/{head[:2]}/{head[2:]}"


def stage(role: str, *, seconds: float = 60) -> dict:
    with isolation.stage_home(base / "homes", UID) as (home, scratch):
        isolation.hand_over(tree, UID)
        try:
            code, out = isolation.run_group(
                [sys.executable, "/probe/uid_agent.py"], cwd=tree, uid=UID, stdin=CANARY,
                deadline=time.monotonic() + seconds,
                env={"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(scratch), "ROLE": role, "HEAD_OBJECT": HEAD_OBJECT})
        finally:
            isolation.take_back(tree, UID)
    return {"code": code, **json.loads(out.splitlines()[-1])}


def uid_processes() -> list[str]:
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            lines = Path(f"/proc/{pid}/status").read_text().splitlines()
        except OSError:
            continue
        uids = next(line for line in lines if line.startswith("Uid:")).split()[1:]
        state = next(line for line in lines if line.startswith("State:")).split()[1]
        if str(UID) in uids and state != "Z":
            found.append(pid)
    return found


status = Path("/proc/self/status").read_text()
report = {"wrapper": {
    "euid": os.geteuid(), "cap_eff": next(x for x in status.splitlines() if x.startswith("CapEff")).split()[1],
    "no_new_privs": next(x for x in status.splitlines() if x.startswith("NoNewPrivs")).split()[1],
    "pid1_holds_canary": CANARY.encode() in Path("/proc/1/environ").read_bytes(),
    "self_holds_canary": CANARY.encode() in Path("/proc/self/environ").read_bytes()}}

report["agent"] = stage("agent")
# Back in the wrapper's hands: everything the agent made is readable and removable, and .git is still ours.
owners = {name: (tree / name).lstat().st_uid for name in ("new.py", "sub", "a.py", "link", "locked", ".git")}
report["after"] = {"owners": owners, "tree_uid_is_root": tree.stat().st_uid == 0,
                   "status": git(tree, "status", "--porcelain", "-uall").splitlines(),
                   "locked_readable": (tree / "locked" / "inner" / "f.py").read_text()}
shutil.rmtree(tree / "locked")
report["after"]["git_head_intact"] = (tree / ".git" / "HEAD").read_text().startswith("ref: ")

report["check"] = stage("check")  # the next stage: its own HOME, with nothing of the agent's in it
report["homes_gone"] = not any(base.joinpath("homes").iterdir())

try:  # a file with a second name can't be handed over: chowning it would hand over its other name too
    os.link(tree / ".git" / "HEAD", tree / "hardlink.py")
    isolation.hand_over(tree, UID)
    report["hardlink_refused"] = False
except isolation.IsolationError:
    report["hardlink_refused"] = True
os.unlink(tree / "hardlink.py")

try:  # a timeout ends the whole process group, children included
    stage("sleeper", seconds=1)
    report["timeout"] = "no error"
except TimeoutError:
    time.sleep(0.5)
    report["timeout"] = "TimeoutError"
report["uid_processes_left"] = uid_processes()

# A daemon that left the stage's process group (setsid, double fork, stdio closed): the stage returns while it
# lives, and the wrapper's sweep must have ended it, whatever its group or session.
report["daemon"] = stage("daemon")
report["daemon_left"] = uid_processes()
print(json.dumps(report))
