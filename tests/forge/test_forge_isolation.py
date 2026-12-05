"""The parts of the uid isolation that don't need two uids (test_forge_uid.py proves the rest in the image):
here the 'agent' is the test's own uid, so chown works without privileges."""

import os
import stat
import subprocess
import sys
import time

import pytest

from fri_forge import isolation

ME = os.getuid()


def make_tree(root):
    tree = root / "tree"
    (tree / ".git").mkdir(parents=True)
    (tree / ".git" / "HEAD").write_text("ref")
    (tree / "src").mkdir()
    (tree / "src" / "a.py").write_text("x = 1\n")
    return tree


def test_handing_over_skips_dot_git_opens_the_top_and_takes_back_what_modes_the_agent_set(tmp_path, monkeypatch):
    tree = make_tree(tmp_path)
    chowned = []
    real = os.lchown
    monkeypatch.setattr(os, "lchown", lambda path, uid, gid: (chowned.append((str(path), uid)), real(path, ME, os.getgid()))[1])
    isolation.hand_over(tree, 4242)
    assert stat.S_IMODE(tree.stat().st_mode) == 0o1777  # sticky: the agent can't rename or remove .git
    assert sorted(p for p, _ in chowned) == sorted(str(tree / n) for n in ("src", "src/a.py"))
    assert all(uid == 4242 for _, uid in chowned)
    # The agent leaves a directory and a file nobody else can read, and a symlink out of the tree.
    (tree / "locked").mkdir()
    (tree / "locked" / "f.py").write_text("y = 2\n")
    (tree / "link").symlink_to("/etc")
    os.chmod(tree / "locked" / "f.py", 0)
    os.chmod(tree / "locked", 0)
    chowned.clear()
    isolation.take_back(tree, 4242)
    assert (tree / "locked" / "f.py").read_text() == "y = 2\n"
    assert os.lstat(tree / "link") and not any(p.startswith("/etc") for p, _ in chowned)  # never followed
    assert not [p for p, _ in chowned if ".git" in p.split("/")[-1:] or "/.git/" in p]
    assert all(uid == os.geteuid() for _, uid in chowned)


def test_a_file_with_a_second_name_is_not_handed_over(tmp_path):
    tree = make_tree(tmp_path)
    os.link(tree / ".git" / "HEAD", tree / "again.py")
    with pytest.raises(isolation.IsolationError):
        isolation.hand_over(tree, ME)
    isolation.take_back(tree, ME)  # taking files back is never refused: cleanup must always be able to run


def test_with_no_uid_nothing_changes_hands(tmp_path, monkeypatch):
    tree = make_tree(tmp_path)
    monkeypatch.setattr(os, "lchown", lambda *a: pytest.fail("chown with no agent uid"))
    isolation.hand_over(tree, None)
    isolation.take_back(tree, None)
    assert not tree.stat().st_mode & stat.S_ISVTX


def test_a_stage_home_is_empty_private_and_gone_afterwards(tmp_path):
    with isolation.stage_home(tmp_path / "homes", None) as (home, scratch):
        assert os.listdir(home) == [] and os.listdir(scratch) == [] and home != scratch
        (home / "planted").write_text("x")
    assert not home.exists() and not scratch.exists()
    with isolation.stage_home(tmp_path / "homes", None) as (again, _):
        assert os.listdir(again) == [] and again != home


def test_a_command_that_runs_out_of_time_loses_its_whole_group(tmp_path):
    pid_file = tmp_path / "pid"
    script = ("import os, subprocess, sys, time\n"
              f"open({str(pid_file)!r}, 'w').write(str(subprocess.Popen(['sleep', '60']).pid))\ntime.sleep(60)\n")
    with pytest.raises(TimeoutError):
        isolation.run_group([sys.executable, "-c", script], cwd=tmp_path, env=dict(os.environ), uid=None,
                            deadline=time.monotonic() + 1.5)
    pid = int(pid_file.read_text())
    for _ in range(100):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.05)
    assert not state or state.startswith("Z")


def test_the_prompt_goes_in_once_and_ticks_run_while_it_waits(tmp_path):
    ticks = []
    code, out = isolation.run_group(
        [sys.executable, "-c", "import sys, time; text = sys.stdin.read(); time.sleep(0.4); print(len(text))"],
        cwd=tmp_path, env=dict(os.environ), uid=None, stdin="x" * 1000, deadline=time.monotonic() + 30,
        tick=lambda: ticks.append(1), tick_every=0.05)
    assert (code, out.strip()) == (0, "1000") and len(ticks) >= 3
