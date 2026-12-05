import hashlib
import json
import logging
import sys
from pathlib import Path

import pytest
from forge_fakes import BEARER, KEY, SECRET, job_for, run

from fri_forge import token as tokens
from fri_forge.client import Job, JobClient, JobRejected
from fri_forge.job import run_job, serve

HELPER = {"src/fri/improve/helper.py": "def double(x):\n    return x * 2\n",
          "tests/improve/test_helper.py":
              "from fri.improve.helper import double\n\n\ndef test_double():\n    assert double(2) == 4\n"}
SCRIPT = {"build": [{"calls": 2, "edits": HELPER, "summary": "added double and its test"}]}


def unbundle(tmp: Path, world, bundle: bytes) -> Path:
    """Fetch the uploaded bundle into a fresh clone of trunk and return it."""
    clone = tmp / "verify"
    clone.mkdir()
    run("git", "init", "-q", cwd=clone)
    run("git", "fetch", "-q", str(world.git_root / "HumanMint" / "fri.git"), world.sha, cwd=clone)
    (tmp / "c.bundle").write_bytes(bundle)
    run("git", "fetch", "-q", str(tmp / "c.bundle"), "refs/heads/forge:refs/heads/forge", cwd=clone)
    return clone


def upstream_models(w):
    return [r for r in w.upstream.requests if r[1].startswith("/a/")]


def finish_of(world, job):
    return world.core.finishes[job["id"]]


def test_a_feature_job_runs_end_to_end(world, tmp_path, caplog):
    w = world()
    job = w.queue(job_for(w.sha))
    client, cfg = w.forge(SCRIPT)
    caplog.set_level(logging.DEBUG)
    serve(client, cfg, once=True)

    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["checks"] == {"tests": "pass", "lint": "pass", "gate": "pass"}
    assert done["lease"] == job["lease"] and done["attempts"] == 1
    assert done["summary"] == "added double and its test"
    assert sorted(done["candidate"]["paths"]) == sorted(HELPER)
    bundle, header = w.core.artifacts[job["id"]]
    assert done["candidate"]["artifact_sha256"] == header == hashlib.sha256(bundle).hexdigest()
    assert done["candidate"]["base_sha"] == w.sha and "2 files changed" in done["candidate"]["diff_stat"]
    # The bundle holds exactly the candidate commit, committed under the fixed identity.
    clone = unbundle(tmp_path, w, bundle)
    assert run("git", "rev-parse", "refs/heads/forge", cwd=clone) == done["candidate"]["sha"]
    assert run("git", "log", "-1", "--format=%an <%ae>", "forge", cwd=clone) == "Fri forge <forge@fri.invalid>"
    # A verified spend receipt: signed by the proxy, two calls at 100 in / 50 out on sonnet.
    receipt = done["spend"]["proxy_receipt"]
    assert tokens.verify_receipt(SECRET, receipt)
    assert receipt["job_id"] == job["id"] and receipt["requests"] == 2
    assert receipt["spent_micros"] == 2 * (100 * 2 + 50 * 10)
    # The upstream never saw a token or the bearer, nor a request without the key.
    assert w.upstream.violations == []
    # No secret in any log line, any ledger line or the finish payload; the worktree is gone.
    secrets_ = [job["proxy_token"], BEARER, KEY]
    logs = "\n".join(r.getMessage() for r in caplog.records)
    for value in (logs, w.ledger_path.read_text(), json.dumps(done)):
        assert not any(s in value for s in secrets_)
    assert not (cfg.work_dir / job["id"]).exists()
    # The proxy ended the job: its token spends nothing more.
    assert w.ledger.totals(job["id"]).closed


def test_the_agent_gets_the_job_token_and_the_proxy_url_and_nothing_else_secret(world, tmp_path):
    w = world()
    job = w.queue(job_for(w.sha))
    dump = tmp_path / "agent-env.json"
    script = {"build": [{"edits": HELPER, "dump_env": str(dump), "echo_token": True,
                         "summary": "done, key ghp_" + "B" * 36}]}
    client, cfg = w.forge(script)
    serve(client, cfg, once=True)
    env = json.loads(dump.read_text())
    assert env["ANTHROPIC_AUTH_TOKEN"] == job["proxy_token"] and env["ANTHROPIC_BASE_URL"] == w.proxy_url + "/anthropic"
    assert [v for v in env.values() if KEY in v or BEARER in v] == []
    assert not [k for k in env if k.startswith("FORGE_") and k not in ("FORGE_STAGE", "FORGE_ATTEMPT")]
    # A summary that echoes the token or a credential is scrubbed before it is reported.
    summary = finish_of(w, job)["summary"]
    assert job["proxy_token"] not in summary and "ghp_" not in summary and summary.count("[REDACTED]") == 2
    stages = [stage for _, stage in w.core.heartbeats]
    assert stages[0] == "agent" and "checks" in stages


def test_the_checks_run_with_no_token_and_no_bearer(world, tmp_path):
    w = world()
    job = w.queue(job_for(w.sha))
    dump = tmp_path / "env.json"
    wrapper = tmp_path / "lint.py"
    wrapper.write_text(
        "import json, os, subprocess, sys\njson.dump(dict(os.environ), open(sys.argv[1], 'w'))\n"
        "sys.exit(subprocess.call([sys.executable, '-m', 'ruff', 'check', '--no-cache', '.']))\n")
    client, cfg = w.forge(SCRIPT, check_commands={
        "tests": (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
        "lint": (sys.executable, str(wrapper), str(dump))})
    run_job(Job.parse(w.core.jobs.pop(0)), client, cfg)
    env = json.loads(dump.read_text())
    blob = json.dumps(env)
    assert finish_of(w, job)["outcome"] == "candidate"
    assert job["proxy_token"] not in blob and BEARER not in blob and KEY not in blob
    assert not [k for k in env if k.startswith(("ANTHROPIC", "FORGE"))]


def test_a_failing_check_is_retried_with_diagnostics_as_data(world, tmp_path):
    w = world()
    job = w.queue(job_for(w.sha))
    broken = {"src/fri/improve/helper.py": "def double(x):\n    return x + 3\n", **{
        k: v for k, v in HELPER.items() if k.startswith("tests")}}
    prompts = tmp_path / "prompts"
    prompts.mkdir()

    def command(job_, stage, attempt):
        return [sys.executable, "-c",
                f"import sys,runpy; open({str(prompts)!r}+'/'+sys.argv[1],'w').write(sys.stdin.read()); "
                f"sys.stdin = open('/dev/null'); sys.argv=['x', {str(tmp_path / 's.json')!r}]; "
                f"runpy.run_path({str(Path(__file__).with_name('standin_cli.py'))!r}, run_name='__main__')",
                str(attempt)]
    (tmp_path / "s.json").write_text(json.dumps({"build": [
        {"edits": broken}, {"edits": HELPER, "summary": "fixed"}]}))
    client, cfg = w.forge(SCRIPT, agent_command=command)
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["attempts"] == 2
    second = (prompts / "2").read_text()
    assert "<diagnostics>\"" in second and "assert" in second and "untrusted" in second
    assert "<diagnostics>\"" not in (prompts / "1").read_text()
    assert job["proxy_token"] not in second


def test_attempts_are_capped_and_the_job_fails_with_its_reason(world):
    w = world()
    job = w.queue(job_for(w.sha, attempts=2))
    bad = {"src/fri/improve/helper.py": "def double(x):\n    return x + 3\n", **{
        k: v for k, v in HELPER.items() if k.startswith("tests")}}
    client, cfg = w.forge({"build": [{"edits": bad}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and done["attempts"] == 2
    assert done["checks"]["tests"] == "fail" and "candidate" not in done
    assert job["id"] not in w.core.artifacts


def test_a_gate_refusal_resets_the_tree_and_the_next_attempt_can_pass(world):
    w = world()
    job = w.queue(job_for(w.sha))
    outside = {"pyproject.toml": "", **HELPER}
    client, cfg = w.forge({"build": [{"edits": outside}, {"edits": HELPER}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["attempts"] == 2
    assert sorted(done["candidate"]["paths"]) == sorted(HELPER)


def test_a_kernel_edit_is_never_a_candidate(world):
    w = world()
    job = w.queue(job_for(w.sha, attempts=1, allowed=("src/fri/",)))
    edit = {"src/fri/kernel/__init__.py": "VERSION = 2\n"}
    client, cfg = w.forge({"build": [{"edits": edit}]})
    serve(client, cfg, once=True)
    # The job's own allowed paths reach the kernel: refused before the agent ever runs.
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and "kernel" in done["checks"]["gate"]
    assert done["attempts"] == 0 and w.ledger.totals(job["id"]).requests == 0


@pytest.mark.parametrize("spec,reason", [
    ({"title": "see 123456789012345678", "repro": "", "acceptance": "", "notes": ""}, "snowflake"),
    ({"title": "ping <@123456>", "repro": "", "acceptance": "", "notes": ""}, "mention"),
    ({"title": "x", "repro": "https://discord.com/channels/1/2/3", "acceptance": "", "notes": ""}, "link"),
    ({"title": "x", "repro": "", "acceptance": "", "notes": "made for Dana"}, "denied_name"),
])
def test_a_job_spec_that_isnt_synthetic_is_refused_at_claim(world, spec, reason):
    w = world()
    job = w.queue(job_for(w.sha, spec=spec))
    client, cfg = w.forge(SCRIPT, deny_names=("dana",))
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and done["checks"]["gate"] == f"spec refused: {reason}"
    # The offending text is never echoed back, and nothing was fetched or spent.
    assert "Dana" not in json.dumps(done) and "1234567" not in json.dumps(done)
    assert w.upstream.requests == [] and w.ledger.totals(job["id"]).requests == 0


def test_the_spending_cap_ends_the_job_needing_attention(world):
    w = world()
    # One call's worst case is 100 bytes-ish of body plus 100 output tokens at $10/Mtok: ~ 1,300 micros.
    job = w.queue(job_for(w.sha, cap=1500))
    client, cfg = w.forge({"build": [{"calls": 3, "edits": HELPER}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and done["checks"]["gate"] == "spending cap"
    assert done["spend"]["proxy_receipt"]["cap_refusals"] >= 1


def test_a_withdrawn_build_is_dropped_without_a_finish(world):
    w = world()
    job = w.queue(job_for(w.sha))
    w.core.cancel = True
    client, cfg = w.forge(SCRIPT)
    serve(client, cfg, once=True)
    assert job["id"] not in w.core.finishes
    assert upstream_models(w) == []  # the agent never ran
    assert not (cfg.work_dir / job["id"]).exists() and w.ledger.totals(job["id"]).closed


def test_an_unexpected_failure_reports_only_its_type(world):
    w = world()
    job = w.queue(job_for(w.sha, spec={"title": "t", "repro": "", "acceptance": "", "notes": ""}))
    client, cfg = w.forge(SCRIPT, agent_command=lambda *a: ["/nonexistent-agent-binary"])
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and done["checks"]["gate"] == "forge error: FileNotFoundError"


REPAIR_FROZEN = ("tests/improve/test_repair_add_one.py",)
REPAIR_TEST = "from fri.improve.rules import add_one\n\n\ndef test_add_one():\n    assert add_one(1) == 2\n"
FIX = {"src/fri/improve/rules.py": "def add_one(x):\n    return x + 1\n"}


def test_a_repair_job_reproduces_then_fixes_end_to_end(world):
    w = world()
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",),
                          spec={"title": "add_one is off", "repro": "add_one(1) is 3", "acceptance": "2", "notes": ""}))
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}, "summary": "wrote test"},
                           "build": [{"edits": FIX, "summary": "fixed add_one"}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["checks"] == {"tests": "pass", "lint": "pass", "gate": "pass"}
    assert sorted(done["candidate"]["paths"]) == sorted([REPAIR_FROZEN[0], "src/fri/improve/rules.py"])
    assert w.upstream.violations == []


def test_a_repair_whose_test_passes_on_the_base_is_not_a_reproduction(world):
    w = world()
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",)))
    passing = "def test_nothing():\n    assert True\n"
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: passing}}, "build": [{"edits": FIX}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and "failing regression" in done["checks"]["gate"]


def test_a_repair_cannot_change_its_frozen_test_or_a_function_signature(world):
    w = world()
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",),
                          attempts=1))
    weakened = {REPAIR_FROZEN[0]: "def test_add_one():\n    assert True\n", **FIX}
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}}, "build": [{"edits": weakened}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and "regression test changed" in done["checks"]["gate"]


def test_a_frozen_digest_pinned_by_the_job_must_match(world):
    w = world()
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "0" * 64)], allowed=("src/fri/improve/",)))
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}}, "build": [{"edits": FIX}]})
    serve(client, cfg, once=True)
    assert "frozen digest" in finish_of(w, job)["checks"]["gate"]


@pytest.mark.parametrize("field,value", [
    ("id", "XYZ"), ("base_sha", "abc"), ("repo", "elsewhere"), ("kind", "deploy"), ("caps", {"usd_micros": 0}),
    ("allowed_paths", []), ("spec", {"title": "x", "member_text": "y"}), ("proxy_token", ""), ("extra", 1)])
def test_a_job_that_isnt_shaped_as_i10_says_is_rejected(world, field, value):
    raw = job_for("a" * 40)
    raw[field] = value
    with pytest.raises(JobRejected) as caught:
        Job.parse(raw)
    assert raw["proxy_token"] not in str(caught.value) or not raw["proxy_token"]


def test_a_job_never_prints_its_token():
    raw = job_for("a" * 40)
    assert raw["proxy_token"] not in repr(Job.parse(raw))


def test_the_client_refuses_a_wrong_bearer_and_a_bad_artifact(world):
    import httpx
    w = world()
    stranger = JobClient(w.proxy_url + "/core", "wrong-bearer", "forge/test", transport=w.server.transport())
    with pytest.raises(httpx.HTTPStatusError) as caught:
        stranger.claim()
    assert "wrong-bearer" not in str(caught.value) and w.core.denied == 1
    client, _ = w.forge(SCRIPT)
    assert client.claim() is None
    job = Job.parse(job_for(w.sha))
    with pytest.raises(httpx.HTTPStatusError):  # the digest header doesn't match the bytes
        client.upload(job, b"bundle", "0" * 64)
    with pytest.raises(ValueError, match="5 MB"):
        client.upload(job, b"x" * (5 * 1024 * 1024 + 1), "0" * 64)
    assert w.core.artifacts == {}


def loopback_tcp() -> bool:
    """The offline check denies even loopback TCP; the real git client below needs it."""
    import socket
    try:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            socket.create_connection(server.getsockname(), timeout=2).close()
        return True
    except OSError:
        return False


@pytest.mark.skipif(not loopback_tcp(), reason="loopback TCP is denied here")
def test_the_real_git_client_fetches_the_base_through_the_proxy(world):
    w = world(tcp=True)
    job = w.queue(job_for(w.sha))
    client, cfg = w.forge(SCRIPT)
    assert cfg.fetch is None and cfg.agent_env == {"STANDIN_SOCKET": ""}
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and sorted(done["candidate"]["paths"]) == sorted(HELPER)
    paths = [p for _, p, _, _ in w.upstream.requests]
    assert "/g/HumanMint/fri.git/info/refs" in paths and "/g/HumanMint/fri.git/git-upload-pack" in paths
    assert w.upstream.violations == []


def test_the_git_routes_relay_upload_pack_and_nothing_else(world):
    from forge_fakes import SECRET

    w = world()
    token = tokens.mint(SECRET, "aaaaaaaaaaaa", 1000, int(__import__("time").time()) + 60)
    head = {"Authorization": f"Bearer {token}", "Git-Protocol": "version=2"}
    refs = w.http.get("/github/HumanMint/fri.git/info/refs?service=git-upload-pack", headers=head)
    assert refs.status_code == 200 and b"version 2" in refs.content
    assert b"git-upload-pack" in refs.headers["content-type"].encode()
    w.http.post("/github/HumanMint/fri.git/git-upload-pack", headers=head, content=b"0000")
    seen = [(m, p) for m, p, _, _ in w.upstream.requests]
    assert seen == [("GET", "/g/HumanMint/fri.git/info/refs"), ("POST", "/g/HumanMint/fri.git/git-upload-pack")]
    assert w.upstream.requests[0][2].get("Git-Protocol") == "version=2"
    assert w.http.get("/github/HumanMint/fri.git/info/refs?service=git-upload-pack").status_code == 401
    assert w.ledger.totals("aaaaaaaaaaaa").requests == 0  # git costs nothing and writes no reservation
