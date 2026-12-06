"""The agent's worktree never holds the held-out evals (D-4b). No agent, uid or sweep runs here: `workspace()`
and the gate run on a synthetic trunk through the offline upstream."""

import subprocess

import pytest
from forge_fakes import TRUNK, job_for, run

from fri_forge.client import Job
from fri_forge.gate import GateRefused, check_commit, check_worktree
from fri_forge.gitpolicy import HELD_OUT, changed_in_checkout
from fri_forge.job import Run

HELD = HELD_OUT + "case-1.json"
FILES = {**TRUNK, HELD: '{"synthetic": true}\n', HELD_OUT + "deep/case-2.json": "{}\n"}


@pytest.fixture
def tree(world):
    w = world(files=FILES)
    _, cfg = w.forge({})
    job = Job.parse(job_for(w.sha))
    r = Run(job, None, cfg)
    policy = r.workspace()
    return r, policy, w.sha


def test_the_agents_tree_can_neither_list_nor_read_the_held_out_folder(tree):
    r, _, _ = tree
    assert not (r.root / HELD_OUT).exists() and not list(r.root.rglob("case-*.json"))
    assert (r.root / "src/fri/improve/rules.py").is_file()  # the rest of the tree is there
    assert HELD in run("git", "ls-files", cwd=r.root).splitlines()  # still in the index, so the base is whole
    assert changed_in_checkout(r.root) == []  # and not shown as deleted


def test_a_candidate_that_leaves_held_out_alone_diffs_cleanly_and_ships_the_folder(tree):
    r, policy, base = tree
    (r.root / "src/fri/improve/new.py").write_text("X = 1\n")
    assert check_worktree(r.root, policy) == ["src/fri/improve/new.py"]
    sha = r.freeze()
    assert check_commit(r.root, sha, policy) == ["src/fri/improve/new.py"]
    assert run("git", "diff", "--name-only", base, sha, cwd=r.root).splitlines() == ["src/fri/improve/new.py"]
    assert HELD in run("git", "ls-tree", "-r", "--name-only", sha, cwd=r.root).splitlines()


def test_adding_a_file_to_the_held_out_folder_is_still_refused(tree):
    r, policy, _ = tree
    (r.root / HELD_OUT).mkdir(parents=True)
    (r.root / HELD_OUT / "added.json").write_text("{}\n")
    with pytest.raises(GateRefused):
        check_worktree(r.root, policy)
    with pytest.raises(subprocess.CalledProcessError):  # and git itself won't stage it past the sparse rules
        r.freeze()


def test_overwriting_an_existing_held_out_file_never_ships(tree):
    r, policy, base = tree
    (r.root / HELD_OUT).mkdir(parents=True)
    (r.root / HELD).write_text('{"synthetic": false}\n')
    (r.root / "src/fri/improve/new.py").write_text("X = 1\n")
    sha = r.freeze()
    assert check_commit(r.root, sha, policy) == ["src/fri/improve/new.py"]
    assert run("git", "rev-parse", f"{sha}:{HELD}", cwd=r.root) == run("git", "rev-parse", f"{base}:{HELD}", cwd=r.root)
