"""Running candidate code as another uid (D-forge §3 step 4).

The wrapper is root inside its container, with only the capabilities this module needs: SETUID and SETGID
to start a process as the agent uid, CHOWN to hand it the tree, KILL to end its process group. Everything the
agent writes, and every check (pytest imports the candidate's tests and any `conftest.py`), runs as that uid:
it can't read the wrapper's or PID 1's `/proc/<pid>/environ` (where the forge bearer is) or memory, can't
write `.git`, and can write only the tree and its own HOME. The tree's top directory stays root's and sticky,
so the agent can add entries but can't rename or remove `.git`. With no uid (tests, a developer's machine)
everything runs as the caller.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Sequence


class IsolationError(Exception):
    """Something in the tree can't safely change hands: the job fails closed."""


class AgentProcessesLeft(IsolationError):
    """A process of the agent uid outlived its stage (or the check that none did failed): the job fails closed."""


def _chown_tree(top: Path, uid: int, gid: int, *, top_too: bool, giving: bool, skip: tuple[str, ...] = ()) -> None:
    """Give `top`'s whole subtree to uid:gid, never following a symlink. Directories end up readable and
    searchable by the new owner, files readable and writable, so the one who takes the tree back can always
    read it. `giving` (the files go to the agent) refuses a file with other hard links: chowning it would
    change its other names too, and one of them could be in `.git`. Taking files back needs no such check.
    The mode changes while the caller still owns the path: before giving it away, after taking it back (the
    wrapper holds CHOWN but not FOWNER, so it can't chmod what it doesn't own)."""
    def fix(path: str, mode: int) -> None:
        wanted = mode | (0o755 if stat.S_ISDIR(mode) else 0o600)
        change = not stat.S_ISLNK(mode)
        if giving and change:
            os.chmod(path, wanted)
        os.lchown(path, uid, gid)
        if not giving and change:
            os.chmod(path, wanted)

    if top_too:
        fix(str(top), os.lstat(top).st_mode)
    stack = [top]
    while stack:
        with os.scandir(stack.pop()) as entries:
            children = list(entries)
        for entry in children:
            if entry.name in skip and os.path.dirname(entry.path) == str(top):
                continue
            info = entry.stat(follow_symlinks=False)
            plain = not stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            if giving and plain and info.st_nlink > 1:
                raise IsolationError("a file in the tree has more than one name")
            fix(entry.path, info.st_mode)
            if stat.S_ISDIR(info.st_mode):
                stack.append(Path(entry.path))


def _seal_git(git: Path) -> None:
    """The wrapper's Git metadata, objects included, readable by no one else: the repair job fetches full
    history, which holds the held-out blobs the working tree leaves out."""
    for here, dirs, files in os.walk(git):
        for name in dirs + files:
            path = os.path.join(here, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700 if name in dirs else 0o600)
    os.chmod(git, 0o700)


def hand_over(tree: Path, uid: int | None) -> None:
    """Before a stage: everything but `.git` is the agent uid's; the top directory is root's, sticky and open.
    `.git` stays the wrapper's and is mode 0700, so the agent uid can neither list nor read it."""
    if uid is None:
        return
    os.chmod(tree, 0o1777)
    if (tree / ".git").is_dir() and not (tree / ".git").is_symlink():
        _seal_git(tree / ".git")
    _chown_tree(tree, uid, uid, top_too=False, giving=True, skip=(".git",))


def take_back(tree: Path, uid: int | None) -> None:
    """After a stage, the agent being gone: everything is the wrapper's again, whatever modes the agent set."""
    if uid is None:
        return
    _chown_tree(tree, os.geteuid(), os.getegid(), top_too=False, giving=False, skip=(".git",))


@contextmanager
def stage_home(parent: Path, uid: int | None) -> Iterator[tuple[Path, Path]]:
    """A fresh, empty HOME and its own temp dir for one stage, gone when the stage ends, so nothing a stage
    writes there (a token a CLI cached, say) is readable by the next."""
    parent.mkdir(exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="h", dir=parent))
    scratch = Path(f"{home}-tmp")
    scratch.mkdir()
    try:
        if uid is not None:
            for path in (home, scratch):
                _chown_tree(path, uid, uid, top_too=True, giving=True)
        yield home, scratch
    finally:
        for path in (home, scratch):
            try:
                if uid is not None:
                    _chown_tree(path, os.geteuid(), os.getegid(), top_too=True, giving=False)
            finally:
                shutil.rmtree(path, ignore_errors=True)


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# The helper's whole program. It runs as the agent uid in a fresh exec with an empty environment and is given
# nothing of the wrapper's: kill(-1) signals every process that uid may signal, the helper itself excepted. It
# repeats until a scan of /proc finds no live process of that uid (kill(-1, 0) can't say so: while the wrapper
# or PID 1 exist it succeeds whether or not anything was signalled). Zombies are dead and reaped by their parent.
# It also refuses to signal anything unless the forge image's marker file exists (a constant here, never an
# argument or variable): the uid checks alone don't know where it runs, and run directly with its caller's own
# uid they pass, which would stop every process of that user.
_SWEEP = """
import os, signal, sys, time


def left(uid, proc="/proc"):
    me = str(os.getpid())
    for pid in filter(str.isdigit, os.listdir(proc)):
        if pid == me:
            continue
        try:
            lines = open(f"{proc}/{pid}/status").read().splitlines()
        except OSError:
            continue  # gone since the listing
        uids = next((x for x in lines if x.startswith("Uid:")), "Uid:").split()[1:]
        state = next((x for x in lines if x.startswith("State:")), "State: ?").split()[1]
        threads = next((x.partition(":")[2].strip() for x in lines if x.startswith("Threads:")), "1")
        done = state == "Z" and threads.isascii() and threads.isdigit() and int(threads) <= 1  # a zombie leader with threads left isn't done
        if str(uid) in uids and not done:
            return True
    return False


def run(uid, wait, kill, scan, now, nap, marked):
    if not marked():
        return 3  # not in the forge image (its root-owned marker file is missing): it signals nothing
    if os.getuid() != uid or os.geteuid() != uid or uid == 0:
        return 2  # started as anyone but the agent uid it was told to sweep: it signals nothing
    end = now() + wait
    while True:
        try:
            kill(-1, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        if not scan(uid):
            return 0
        if now() >= end:
            return 1
        nap(0.02)


if __name__ == "__main__":
    sys.exit(run(int(sys.argv[2]), float(sys.argv[1]), os.kill, left, time.monotonic, time.sleep,
                  lambda: os.path.isfile("/etc/fri-forge-sweep")))
"""
SWEEP_WAIT = 5.0


def _spawn(uid: int, wait: float) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-I", "-c", _SWEEP, str(wait), str(uid)], cwd="/", env={}, user=uid, group=uid, extra_groups=[],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def kill_agent_processes(uid: int | None, wait: float = SWEEP_WAIT) -> None:
    """After a stage: end every process of the agent uid, not only the stage's process group (a daemon that
    called setsid is in no group the wrapper holds). With no separate agent uid there is nothing to sweep, and
    this never runs as or against the wrapper's own uid. A helper that fails, dies or hangs means processes
    remain: the job fails, it never proceeds."""
    if uid is None or uid == 0 or uid == os.geteuid():
        return
    try:
        helper = _spawn(uid, wait)
    except OSError:
        raise AgentProcessesLeft("agent processes outlived the stage") from None
    try:
        done = helper.wait(timeout=wait + 5) == 0
    except subprocess.TimeoutExpired:
        helper.kill()
        done = False
    if not done:
        raise AgentProcessesLeft("agent processes outlived the stage")


def run_group(argv: Sequence[str], *, cwd: Path, env: dict[str, str], uid: int | None, deadline: float,
              stdin: str | None = None, tick: Callable[[], None] | None = None, tick_every: float = 30,
              merge_stderr: bool = False) -> tuple[int, str]:
    """(exit status, output) of a command in its own session as `uid`. `tick` runs every `tick_every` seconds
    while it works (a heartbeat); it may raise to withdraw the job. `deadline` is a `time.monotonic()` time.
    The whole process group is killed on a timeout, on any exception, and when the command is done, and then
    every other process of `uid` too, so nothing it started outlives the stage."""
    who = {} if uid is None else {"user": uid, "group": uid, "extra_groups": []}
    proc = subprocess.Popen(
        list(argv), cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL, text=True, start_new_session=True, **who)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("time limit")
            try:
                out, _ = proc.communicate(stdin, timeout=min(tick_every, remaining) if tick else remaining)
                return proc.returncode, out
            except subprocess.TimeoutExpired:
                stdin = None  # the prompt goes in once; waiting again takes no input
                if tick:
                    tick()
    finally:
        kill_group(proc.pid)
        proc.poll() is None and proc.wait()
        kill_agent_processes(uid)
