"""The agent uid, proved against the built forge image (CI's `forge-images` job sets FORGE_IMAGE). A process
as that uid, started by the wrapper's own isolation code in a container with the compose file's flags, can't
read PID 1's or the wrapper's environment (where a canary bearer sits) or memory, can't write `.git`, can't
write outside its tree and HOME, and can't find the canary in any file it can read."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from forge_fakes import CAPS

IMAGE = os.environ.get("FORGE_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE or not sys.platform.startswith("linux"),
                                reason="needs the built forge image and Docker on Linux (CI's forge-images job)")
HERE = Path(__file__).resolve().parent
CANARY = "canary-bearer-" + secrets.token_hex(16)
AGENT_UID = 10002


@pytest.fixture(scope="module")
def report():
    command = ["docker", "run", "--rm", "--init", "--user", "0:0", "--network", "none", "--read-only",
               "--cap-drop", "ALL", *[flag for cap in CAPS for flag in ("--cap-add", cap)],
               "--security-opt", "no-new-privileges:true",
               "--tmpfs", "/tmp:rw,nosuid,mode=0755,size=64m", "--tmpfs", "/work:rw,nosuid,mode=0755,size=256m",
               "-e", f"FORGE_BEARER={CANARY}", "-v", f"{HERE}:/probe:ro", IMAGE, "python", "/probe/uid_probe.py"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stderr[-3000:]
    assert CANARY not in done.stdout + done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_the_wrapper_holds_exactly_four_capabilities_and_the_bearer_is_where_the_test_expects_it(report):
    wrapper = report["wrapper"]
    assert wrapper["euid"] == 0 and wrapper["no_new_privs"] == "1"
    assert int(wrapper["cap_eff"], 16) == sum(1 << bit for bit in (0, 5, 6, 7))  # CHOWN, KILL, SETGID, SETUID
    # The test means something only if the canary really is in both environments the agent must not read.
    assert wrapper["pid1_holds_canary"] and wrapper["self_holds_canary"]


def test_the_agent_runs_as_its_own_uid_with_no_groups_and_no_canary_in_its_environment(report):
    agent = report["agent"]
    assert (agent["uid"], agent["euid"], agent["gid"], agent["groups"]) == (AGENT_UID, AGENT_UID, AGENT_UID, [])
    assert agent["env_has_canary"] is False and agent["code"] == 0


def test_the_agent_cannot_read_pid_1_or_the_wrappers_environment_or_memory(report):
    reads = report["agent"]["reads"]
    assert reads["pid1_environ"] == "EACCES" and reads["wrapper_environ"] == "EACCES" and reads["wrapper_mem"] == "EACCES"
    assert report["agent"]["environ_readable_pids"] == [report["agent"]["own_pid"]]
    assert report["agent"]["signal_wrapper"] == "EPERM" and report["agent"]["setuid_root"] == "EPERM"


def test_the_canary_bearer_is_in_no_file_the_agent_can_read(report):
    assert report["agent"]["canary_found_in"] == []


def test_the_agent_cannot_write_dot_git(report):
    git = report["agent"]["git"]
    assert set(git) == {"create", "edit_head", "edit_config", "unlink_head", "rename", "rmdir", "mkdir_inside", "link_in"}
    assert all(result in ("EACCES", "EPERM") for result in git.values()), git


def test_the_agent_cannot_list_or_read_the_wrappers_git_metadata_objects_included(report):
    reads = report["agent"]["git_read"]
    assert set(reads) == {"stat_git", "list_git", "read_head", "read_config", "list_objects", "read_object", "list_packed"}
    assert set(reads.values()) == {"EACCES"}, reads
    assert report["agent"]["code"] == 0 and report["check"]["code"] == 0  # and the stages that need no .git still work


def test_the_agent_can_write_only_its_tree_and_its_own_home(report):
    outside = report["agent"]["outside"]
    assert outside and all(result in ("EACCES", "EPERM", "EROFS", "ENOENT") for result in outside.values()), outside
    assert set(report["agent"]["inside"].values()) == {"ok"}


def test_the_wrapper_takes_the_tree_back_whatever_the_agent_did_to_it(report):
    after = report["after"]
    assert set(after["owners"].values()) == {0} and after["tree_uid_is_root"] and after["git_head_intact"]
    assert "?? new.py" in after["status"] and any("sub/" in line for line in after["status"])
    assert after["locked_readable"] == "z = 3\n"


def test_each_stage_has_its_own_empty_home_and_none_outlives_its_stage(report):
    agent, check = report["agent"], report["check"]
    assert agent["home_listing"] == [] and check["home_listing"] == [] and agent["home"] != check["home"]
    assert report["homes_gone"] and check["uid"] == AGENT_UID and check["code"] == 0


def test_a_file_with_two_names_is_never_handed_over(report):
    assert report["hardlink_refused"] is True


def test_a_timeout_ends_the_whole_process_group(report):
    assert report["timeout"] == "TimeoutError" and report["uid_processes_left"] == []


def test_no_process_of_the_agent_uid_outlives_a_stage_whatever_its_group_or_session(report):
    daemon = report["daemon"]
    # The test means something only if the daemon was alive, in a session of its own, when the stage returned.
    assert daemon["daemon_alive"] and daemon["daemon_sid"] != daemon["own_sid"] and daemon["code"] == 0
    assert report["daemon_left"] == []


HELD = "src/fri/evals/fixtures/held_out"
OPS = HERE.parents[1] / "ops" / "forge"


def test_the_forge_image_holds_no_held_out_copy():
    done = subprocess.run(["docker", "run", "--rm", "--network", "none", IMAGE, "sh", "-c",
                           f"test -d /app/src/fri && ! test -e /app/{HELD}"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


def test_the_forge_ignore_file_keeps_a_synthetic_held_out_folder_out_of_a_build(tmp_path):
    """The real ignore file, against a tiny context with a synthetic held-out file, so the exclusion is shown to
    work whether or not the repository itself has the folder."""
    (tmp_path / HELD).mkdir(parents=True)
    (tmp_path / HELD / "case.json").write_text("{}\n")
    (tmp_path / "src/fri/ok.py").write_text("X = 1\n")
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / "Dockerfile.forge").write_text("FROM python:3.11-slim-bookworm\nCOPY src /app/src\n")
    (tmp_path / "Dockerfile.forge.dockerignore").write_text((OPS / "Dockerfile.forge.dockerignore").read_text())
    tag = "fri-forge-ignore-check:" + secrets.token_hex(4)
    built = subprocess.run(["docker", "build", "-f", str(tmp_path / "Dockerfile.forge"), "-t", tag, str(tmp_path)],
                           capture_output=True, text=True, timeout=600)
    try:
        assert built.returncode == 0, built.stderr[-2000:]
        done = subprocess.run(["docker", "run", "--rm", "--network", "none", tag, "sh", "-c",
                               f"test -f /app/src/fri/ok.py && ! test -e /app/{HELD}"], capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, "the held-out folder is in the build"
    finally:
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, timeout=120)
