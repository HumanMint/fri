"""D-4b correction round 2: the terminal refusal comes first, the wrapper's Git metadata is sealed, the checks'
archive leaves out the held-out folder. No agent, uid or sweep runs here: the agent-uid stage is faked at
`run_group`, and nothing signals a process."""

import os
import stat
import sys

import pytest
from forge_fakes import TRUNK, job_for, run
from test_forge_proxy import BODY, MESSAGES, mint, send, upstream_calls

from fri_forge import isolation
from fri_forge.client import Job
from fri_forge.gitpolicy import HELD_OUT
from fri_forge.job import Run

FILES = {**TRUNK, HELD_OUT + "case-1.json": '{"synthetic": true}\n', HELD_OUT + "deep/case-2.json": "{}\n"}


@pytest.fixture
def w(world):
    return world()


# --- the first refusal is terminal, before any other check ---------------------------------------------------

@pytest.mark.parametrize("path", [MESSAGES + "?beta=false", MESSAGES + "?x=1&beta=true", MESSAGES + "/count_tokens?x=1",
                                  MESSAGES + "?beta", MESSAGES, MESSAGES + "/count_tokens"])
def test_after_the_first_refusal_every_later_request_is_job_refused_an_off_allowlist_query_included(w, path):
    assert send(w, token=mint(), body={**BODY, "mcp_servers": []}).status_code == 403
    reply = send(w, path=path, token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "job_refused"
    assert upstream_calls(w) == []
    # The ledger keeps the first refusal: no second one is recorded, and the first's field and code stand.
    assert send(w, "GET", "/refusals", token=mint(), body=None).json() == {
        "count": 1, "field": "mcp_servers", "code": "tool_not_allowed"}


def test_an_off_allowlist_query_without_an_earlier_refusal_is_still_named_and_recorded(w):
    reply = send(w, path=MESSAGES + "?beta=false", token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "query_not_allowed"
    assert send(w, "GET", "/refusals", token=mint(), body=None).json() == {"count": 1, "field": "query", "code": "query_not_allowed"}


# --- the wrapper's Git metadata is sealed before any stage the agent uid runs --------------------------------

def modes(top):
    return {os.path.join(here, name): stat.S_IMODE(os.lstat(os.path.join(here, name)).st_mode)
            for here, dirs, files in os.walk(top) for name in dirs + files}


def test_hand_over_seals_dot_git_and_its_objects_so_the_agent_uid_cannot_list_or_read_it(tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    tree.mkdir()
    run("git", "init", "-q", cwd=tree)
    (tree / "a.py").write_text("x = 1\n")
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "--allow-empty", "-m", "t", cwd=tree)
    run("git", "add", "-A", cwd=tree)
    run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "u", cwd=tree)
    before = modes(tree / ".git")
    assert any(m & 0o077 for m in before.values())  # git's own modes let others in, as the witness found
    monkeypatch.setattr(os, "lchown", lambda *a: None)  # no real uid: only the modes are looked at
    isolation.hand_over(tree, 4242)
    after = modes(tree / ".git")
    assert after and all(mode & 0o077 == 0 for mode in after.values()), {p: oct(m) for p, m in after.items() if m & 0o077}
    assert stat.S_IMODE(os.lstat(tree / ".git").st_mode) == 0o700
    assert os.lstat(tree / ".git").st_uid == os.getuid()  # still the wrapper's, never handed over
    assert any("objects" in path for path in after)


def test_every_stage_the_agent_uid_runs_has_dot_git_sealed_before_it_starts(world, monkeypatch):
    w = world(files=FILES)
    _, cfg = w.forge({})
    object.__setattr__(cfg, "agent_uid", 4242)
    r = Run(Job.parse(job_for(w.sha)), None, cfg)
    r.workspace()
    assert any(m & 0o077 for m in modes(r.root / ".git").values())
    seen = []
    monkeypatch.setattr(os, "lchown", lambda *a: None)
    monkeypatch.setattr(isolation, "run_group", lambda argv, cwd, **kw: (seen.append(modes(cwd / ".git")), (0, ""))[1])
    r.stage(["true"], {}, deadline=1e12)  # the agent stage
    r.check(["true"], stage="reproduce")  # the reproduction check, in the original checkout
    r.check(["true"], sha=w.sha, stage="checks")  # a check on a copy of a commit: no .git in it at all
    assert len(seen) == 3
    for tree_modes in seen[:2]:
        assert tree_modes and all(mode & 0o077 == 0 for mode in tree_modes.values())
    assert seen[2] == {}


# --- the checks' archive leaves out the held-out folder ------------------------------------------------------

def test_a_check_on_a_copy_of_a_commit_cannot_read_the_held_out_folder_because_it_is_not_there(world):
    w = world(files=FILES)
    _, cfg = w.forge({})
    r = Run(Job.parse(job_for(w.sha)), None, cfg)
    r.workspace()
    (r.root / "src/fri/improve/new.py").write_text("X = 1\n")
    sha = r.freeze()
    assert HELD_OUT + "case-1.json" in run("git", "ls-tree", "-r", "--name-only", sha, cwd=r.root).splitlines()  # the commit has it
    probe = ("import os, sys\n"
             "print(os.path.exists(sys.argv[1]), [n for h, d, f in os.walk('.') for n in d + f if 'held_out' in h + n or n.startswith('case-')],"
             " os.path.isfile('src/fri/improve/new.py'))")
    code, out = r.check([sys.executable, "-c", probe, HELD_OUT], sha=sha, stage="checks")
    assert code == 0 and out.strip() == "False [] True", out
