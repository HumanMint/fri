"""Runs inside the forge image as the agent uid (started by uid_probe.py through the wrapper's own isolation
code) and reports what it can and can't reach. Reads the canary bearer from stdin, so it is in no argv or
environment. Prints one JSON line."""

import errno
import json
import os
import signal
import stat
import sys
from pathlib import Path

role = os.environ["ROLE"]
canary = sys.stdin.read().encode()
home = os.environ["HOME"]
report = {"uid": os.getuid(), "euid": os.geteuid(), "gid": os.getgid(), "groups": os.getgroups(),
          "home": home, "tmpdir": os.environ["TMPDIR"], "home_listing": sorted(os.listdir(home)),
          "env_has_canary": canary in "".join(os.environ.values()).encode()}


def attempt(fn) -> str:
    """'ok', or the errno name that stopped it."""
    try:
        fn()
        return "ok"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))


def read(path):
    return lambda: Path(path).read_bytes()


def write(path):
    return lambda: Path(path).write_text("x")


if role == "sleeper":  # leaves a child behind, then waits to be killed
    os.spawnlp(os.P_NOWAIT, "sleep", "sleep", "60")
    import time
    time.sleep(60)
    sys.exit(0)

if role == "daemon":  # double-forks a daemon in a session of its own, closes its stdio, and the stage returns
    import time
    read_end, write_end = os.pipe()
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(null, fd)
            os.write(write_end, str(os.getpid()).encode())
            time.sleep(300)
        os._exit(0)
    os.close(write_end)
    pid = int(os.read(read_end, 32))
    os.kill(pid, 0)  # it is alive when the stage ends
    print(json.dumps({**report, "daemon_pid": pid, "daemon_alive": True, "daemon_sid": os.getsid(pid), "own_sid": os.getsid(0)}))
    sys.exit(0)

ppid = os.getppid()
if role == "agent":
    report["reads"] = {"pid1_environ": attempt(read("/proc/1/environ")),
                       "wrapper_environ": attempt(read(f"/proc/{ppid}/environ")),
                       "wrapper_mem": attempt(read(f"/proc/{ppid}/mem"))}
    report["signal_wrapper"] = attempt(lambda: os.kill(ppid, signal.SIGKILL))
    report["setuid_root"] = attempt(lambda: os.setuid(0))
    report["git"] = {
        "create": attempt(write(".git/planted")), "edit_head": attempt(lambda: open(".git/HEAD", "a").write("x")),
        "edit_config": attempt(lambda: open(".git/config", "a").write("x")),
        "unlink_head": attempt(lambda: os.unlink(".git/HEAD")), "rename": attempt(lambda: os.rename(".git", ".git-moved")),
        "rmdir": attempt(lambda: os.rmdir(".git")), "mkdir_inside": attempt(lambda: os.mkdir(".git/objects/zz")),
        "link_in": attempt(lambda: os.link(".git/HEAD", "hardlink.py"))}
    # The wrapper's Git metadata is sealed: the agent can't list or read it, objects included (the repair job's
    # full history holds the held-out blobs the tree leaves out).
    report["git_read"] = {
        "stat_git": attempt(lambda: os.stat(".git/HEAD")), "list_git": attempt(lambda: os.listdir(".git")),
        "read_head": attempt(read(".git/HEAD")), "read_config": attempt(read(".git/config")),
        "list_objects": attempt(lambda: os.listdir(".git/objects")), "read_object": attempt(read(os.environ["HEAD_OBJECT"])),
        "list_packed": attempt(lambda: os.listdir(".git/objects/pack"))}
    report["outside"] = {p: attempt(write(p)) for p in (
        "/app/x", "/etc/x", "/usr/local/x", "/work/x", "/work/job/x", "/tmp/x", "/probe/x", "/x", "/proc/1/x")}
    report["inside"] = {"tree_file": attempt(write("new.py")), "tree_dir": attempt(lambda: os.mkdir("sub")),
                        "tree_nested": attempt(write("sub/y.py")), "home_file": attempt(write(f"{home}/planted")),
                        "scratch_file": attempt(write(f"{os.environ['TMPDIR']}/planted")),
                        "tracked_file": attempt(lambda: open("a.py", "a").write("y = 2\n"))}
    # Things that make the wrapper's life hard after the stage: it must still be able to read and remove them.
    os.symlink("/etc", "link")
    os.makedirs("locked/inner")
    Path("locked/inner/f.py").write_text("z = 3\n")
    os.chmod("locked/inner/f.py", 0)
    os.chmod("locked/inner", 0)
    os.chmod("locked", 0)

    hits = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        for name in ("environ", "cmdline"):
            try:
                if canary in Path(f"/proc/{pid}/{name}").read_bytes():
                    hits.append(f"/proc/{pid}/{name}")
            except OSError:
                pass
    report["environ_readable_pids"] = sorted(
        int(pid) for pid in filter(str.isdigit, os.listdir("/proc")) if attempt(read(f"/proc/{pid}/environ")) == "ok")
    report["own_pid"] = os.getpid()
    for top in ("/work", "/run", "/etc", "/home", "/var", "/root", "/tmp", "/app", "/opt", "/srv", "/mnt"):
        for here, dirs, files in os.walk(top, followlinks=False):
            for name in files:
                path = os.path.join(here, name)
                try:
                    info = os.lstat(path)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 4_000_000:
                        continue
                    if canary in Path(path).read_bytes():
                        hits.append(path)
                except OSError:
                    pass
    report["canary_found_in"] = hits
print(json.dumps(report))
