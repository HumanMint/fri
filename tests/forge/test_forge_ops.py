import re
from pathlib import Path

import pytest
from forge_fakes import CAPS, job_for

from fri_forge import __main__ as entry
from fri_forge.client import Job

OPS = Path(__file__).resolve().parents[2] / "ops" / "forge"


def service(name: str) -> str:
    text = (OPS / "compose.yml").read_text()
    return re.search(rf"^  {name}:\n(.*?)(?=^  \w|^\w)", text, re.S | re.M).group(1)


def test_the_forges_only_peer_is_the_proxy_on_a_network_with_no_route_out():
    text = (OPS / "compose.yml").read_text()
    forge, proxy = service("forge"), service("proxy")
    assert re.search(r"networks: \[forge-internal\]\n", forge)
    assert re.search(r"^  forge-internal:\n    internal: true", text, re.M)
    assert re.search(r"networks: \[forge-internal, egress\]", proxy) and "egress" not in forge
    assert "internal" not in re.search(r"^  egress:.*$", text, re.M).group(0)
    for banned in ("ports:", "volumes:", "secrets:", "env_file", "docker.sock", "network_mode", "privileged", "pid:"):
        assert banned not in forge, banned
    assert "ports:" not in proxy and "docker.sock" not in proxy


def test_the_forge_holds_only_its_bearer_and_the_proxy_holds_the_key_as_a_file():
    forge, proxy = service("forge"), service("proxy")
    env = re.findall(r"^      (\w+):", forge.split("environment:")[1].split("depends_on")[0], re.M)
    assert env == ["FORGE_BEARER", "FORGE_CORE_URL", "FORGE_PROXY_URL"]
    assert "secrets: [coding_key, hmac_secret]" in proxy and "PROXY_KEY_FILE: /run/secrets/coding_key" in proxy
    assert not re.search(r"(?i)api_key|ANTHROPIC|sk-", (OPS / "compose.yml").read_text())


def test_the_proxy_runs_unprivileged_and_read_only():
    block = service("proxy")
    for line in ('user: "10001:10001"', "read_only: true", "cap_drop: [ALL]", '"no-new-privileges:true"',
                 "pids_limit:", "mem_limit:", "cpus:"):
        assert line in block, line
    assert "cap_add" not in block


def test_the_forge_is_root_with_four_capabilities_and_nothing_else_so_the_agent_can_be_another_uid():
    block = service("forge")
    for line in ('user: "0:0"', "read_only: true", "cap_drop: [ALL]", '"no-new-privileges:true"',
                 "pids_limit:", "mem_limit:", "cpus:", "init: true"):
        assert line in block, line
    assert re.findall(r"cap_add: \[(.*?)\]", block) == [", ".join(CAPS)]
    # No world-writable place for the agent but its tree and HOME, which the wrapper makes under /work.
    assert re.search(r'"/work:rw,nosuid,mode=0755', block) and re.search(r'"/tmp:rw,nosuid,mode=0755', block)
    assert "uid=" not in block


@pytest.mark.parametrize("name,user", [("Dockerfile.forge", "USER 0:0"), ("Dockerfile.proxy", "USER 10001:10001")])
def test_the_images_name_their_user_and_bake_in_no_secret(name, user):
    text = (OPS / name).read_text()
    assert user in text and "FROM python:3.11-slim-bookworm" in text
    assert not re.search(r"(?im)^(ENV|ARG)\s+\S*(KEY|TOKEN|SECRET|BEARER)", text)
    assert "uv sync --frozen" in text and "COPY src" in text
    assert "UV_OFFLINE=1" in text or name.endswith("proxy")


def test_the_forge_image_has_its_agent_uid_and_the_wrapper_refuses_to_run_as_root_without_it(monkeypatch):
    text = (OPS / "Dockerfile.forge").read_text()
    assert "useradd --uid 10002" in text and "FORGE_AGENT_UID=10002" in text
    env = {"FORGE_BEARER": "b", "FORGE_CORE_URL": "http://p/core", "FORGE_PROXY_URL": "http://p"}
    monkeypatch.setattr(entry.os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="FORGE_AGENT_UID"):
        entry.forge_config(env)
    with pytest.raises(SystemExit, match="FORGE_AGENT_UID"):
        entry.forge_config({**env, "FORGE_AGENT_UID": "0"})
    client, cfg = entry.forge_config({**env, "FORGE_AGENT_UID": "10002"})
    client.close()
    assert cfg.agent_uid == 10002


def test_the_claude_command_is_file_tools_only_and_the_tier_map_picks_the_model():
    def command(kind):
        return entry.claude_command(Job.parse(job_for("a" * 40, kind=kind, frozen=[("tests/x.py", "")])), "build", 1)
    feature, repair = command("feature"), command("repair")
    assert feature[feature.index("--model") + 1] == "claude-sonnet-5-5"
    assert repair[repair.index("--model") + 1] == "claude-opus-5-5"
    assert feature[feature.index("--allowedTools") + 1] == "Read,Edit,Write,Glob,Grep"
    assert "Bash" not in " ".join(feature) and "--max-turns" in feature


def test_the_entry_point_wires_the_proxy_from_files_and_the_forge_from_its_environment(tmp_path):
    (tmp_path / "key").write_text("test-key-value\n")
    (tmp_path / "secret").write_text("test-secret-value\n")
    env = {"PROXY_KEY_FILE": str(tmp_path / "key"), "PROXY_SECRET_FILE": str(tmp_path / "secret"),
           "PROXY_LEDGER": str(tmp_path / "ledger"), "PROXY_MONTHLY_CAP_MICROS": "5000000"}
    assert entry.proxy_app(env) is not None
    assert "test-key-value" not in repr(entry.ProxyConfig(secret=b"x", api_key="test-key-value", prices={},
                                                          monthly_cap_micros=1))
    with pytest.raises(KeyError):
        entry.proxy_app({k: v for k, v in env.items() if k != "PROXY_KEY_FILE"})
    client, cfg = entry.forge_config({"FORGE_BEARER": "test-bearer", "FORGE_CORE_URL": "http://proxy:8080/core",
                                      "FORGE_PROXY_URL": "http://proxy:8080", "FORGE_AGENT_UID": "10002"})
    assert cfg.secrets == ("test-bearer",) and cfg.work_dir == Path("/work")
    client.close()
    assert entry.main([]) == 2


def test_the_forge_image_build_leaves_the_held_out_folder_out_of_its_inputs():
    ignore = [x for x in (OPS / "Dockerfile.forge.dockerignore").read_text().splitlines() if not x.startswith("#")]
    held = "src/fri/evals/fixtures/held_out"
    assert "!src/**" in ignore and any(line.startswith(held) for line in ignore)
    assert max(i for i, line in enumerate(ignore) if line.startswith(held)) > ignore.index("!src/**")  # the last rule wins
    assert ignore[:5] == ["**", "!pyproject.toml", "!uv.lock", "!src/", "!src/**"]  # the rest as the root's .dockerignore
    assert not (OPS / "Dockerfile.proxy.dockerignore").exists()  # the other images are unchanged
    assert "held_out" not in (Path(__file__).resolve().parents[2] / ".dockerignore").read_text()
