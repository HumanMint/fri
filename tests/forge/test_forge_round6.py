"""D-4b round 3: the first refusal is terminal on every authenticated route, the recorder writes only a
successful recording, config values come from a closed vocabulary. No agent, uid or sweep runs here; the
CLI is a faked runner that sends one request to the loopback proxy."""

import ast
import inspect
import json
import re
import subprocess

import httpx
import pytest
from cli_record import UNKNOWN, main, shape, structure, validate, write
from test_forge_job import loopback_tcp
from test_forge_proxy import BODY, MESSAGES, mint, send

from fri_forge import proxy

EXEMPT = {"receipt", "refusals", "close"}  # what the wrapper needs after a refusal
RELAYED = {"core"}  # fri-core authenticates the forge bearer itself; the proxy checks no job token there


@pytest.fixture
def w(world):
    return world()


def refuse_first(w):
    assert send(w, token=mint(), body={**BODY, "mcp_servers": []}).status_code == 403


def expand(pattern: str) -> list[str]:
    """Every literal path a route() regex accepts: each `(a|b)` group tried both ways, `[0-9a-f]{12}` as a job ID."""
    pattern = pattern.replace("\\.", ".").replace("[0-9a-f]{12}", "a" * 12)
    group = re.search(r"\(([^()]+)\)", pattern)
    if not group:
        return [pattern]
    return [p for alt in group[1].split("|") for p in expand(pattern[:group.start()] + alt + pattern[group.end():])]


def accepted_requests() -> list[tuple[str, str, str, str]]:
    """(method, path, query, route name) for every request route() accepts, found by probing every path and
    query literal in route()'s own source, so a route added to it is walked without editing this test."""
    constants = {n.value for n in ast.walk(ast.parse(inspect.getsource(proxy.route))) if isinstance(n, ast.Constant)
                 and isinstance(n.value, str)}
    paths = [p for c in constants if c.startswith("/") for p in expand(c)]
    queries = ["", *sorted(c for c in constants if "=" in c)]
    found = [(m, p, q, got[0]) for m in ("GET", "POST", "PUT") for p in paths for q in queries
             if (got := proxy.route(m, p, q, proxy.Upstreams(core="http://core.invalid")))]
    assert {name for *_, name in found} >= {"messages", "count", "git", "receipt", "refusals", "close", "core"}, found
    return found


def test_after_the_first_refusal_every_route_the_proxy_accepts_is_job_refused_but_three(w):
    refuse_first(w)
    walked = [r for r in accepted_requests() if r[3] not in RELAYED]
    off = [("GET", "/anthropic/v1/models", "", "off"), ("POST", MESSAGES, "beta=false", "off"),
           ("POST", "/anthropic/v1/complete", "", "off"), ("GET", "/anywhere", "x=1", "off")]
    for method, path, query, name in sorted(walked + off, key=lambda r: r[3] == "close"):  # close ends the job: last
        reply = send(w, method, path + ("?" + query if query else ""), token=mint(), content=json.dumps(BODY).encode(),
                     headers={"Content-Type": "application/json"})
        if name in EXEMPT:
            assert reply.status_code == 200, (method, path, query)
        else:
            assert reply.status_code == 403 and reply.json()["error"]["type"] == "job_refused", (method, path, query, name)
    assert [r for r in w.upstream.requests if r[1].startswith(("/a/", "/g/"))] == []
    assert send(w, "GET", "/refusals", token=mint(), body=None).json()["count"] == 1  # none of them recorded another


def test_an_unauthenticated_request_is_refused_as_before_whatever_the_job_holds(w):
    refuse_first(w)
    assert send(w, "GET", "/anthropic/v1/models", body=None).json()["error"]["type"] == "not_allowed"
    assert send(w, "GET", "/anthropic/v1/models", token=mint(secret=b"y" * 32), body=None).json()["error"]["type"] == "not_allowed"
    assert send(w, token=mint(secret=b"y" * 32)).json()["error"]["type"] == "token_signature"
    assert send(w, "GET", "/github/HumanMint/fri.git/info/refs?service=git-upload-pack", body=None).status_code == 401


def test_model_discovery_and_the_git_relay_after_the_first_refusal_are_job_refused_and_not_forwarded(w):
    refuse_first(w)
    for path in ("/anthropic/v1/models", "/github/HumanMint/fri.git/info/refs?service=git-upload-pack"):
        reply = send(w, "GET", path, token=mint(), body=None)
        assert reply.status_code == 403 and reply.json()["error"]["type"] == "job_refused", path
    assert send(w, "POST", "/github/HumanMint/fri.git/git-upload-pack", token=mint(), body=None).json()["error"]["type"] == "job_refused"
    assert w.upstream.requests == []
    assert send(w, "GET", "/receipt", token=mint(), body=None).status_code == 200
    assert send(w, "GET", "/refusals", token=mint(), body=None).json()["count"] == 1
    assert send(w, "POST", "/close", token=mint(), body=None).status_code == 200


# --- the recorder writes only a successful recording ---------------------------------------------------------

HEADERS = {"anthropic-version": "2023-06-01", "anthropic-beta": "claude-code-20250219"}


def one(status=200, route="/anthropic/v1/messages?beta=true"):
    return shape("POST", route, HEADERS, json.dumps({"model": "claude-sonnet-5-5", "max_tokens": 64}).encode(), status)


def fake_side(item):
    return {**item, "route": item["route"][len("/anthropic"):]}


@pytest.mark.parametrize("status", [502, 404, 301, 100])
def test_a_recorded_response_that_is_not_2xx_writes_nothing(tmp_path, status):
    out = tmp_path / "f.json"
    with pytest.raises(ValueError):
        write(out, "2.1.337", [one(status)], [fake_side(one())], 44)  # the proxy's answer
    with pytest.raises(ValueError):
        write(out, "2.1.337", [one()], [fake_side(one(status))], 44)  # the fake's answer
    assert not out.exists()


def test_a_recorded_response_with_no_status_writes_nothing(tmp_path):
    out = tmp_path / "f.json"
    no_status = shape("POST", "/v1/messages?beta=true", HEADERS, b"{}")
    with pytest.raises(ValueError):
        write(out, "2.1.337", [one()], [no_status], 44)
    assert not out.exists()


def faked_cli(tmp_path, returncode=0, timeout=False):
    """A runner that stands in for the CLI: it sends one valid request to the proxy named in its environment, then exits."""
    ran = []

    def run(command, **kwargs):
        if "--version" in command:
            return subprocess.CompletedProcess(command, 0, stdout="2.1.337 (Claude Code)\n", stderr="")
        env = dict(item.split("=", 1) for item in command if item.startswith(("ANTHROPIC_BASE_URL=", "ANTHROPIC_AUTH_TOKEN=")))
        reply = httpx.post(env["ANTHROPIC_BASE_URL"] + "/v1/messages?beta=true", headers={
            "Authorization": "Bearer " + env["ANTHROPIC_AUTH_TOKEN"], **HEADERS},
            json={"model": "claude-sonnet-5-5", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]})
        assert reply.status_code == 200
        ran.append(command)
        if timeout:
            raise subprocess.TimeoutExpired(command, 120)
        return subprocess.CompletedProcess(command, returncode, stdout="ok", stderr="")

    return run, ran


@pytest.mark.skipif(not loopback_tcp(), reason="loopback TCP is denied here")
@pytest.mark.parametrize("returncode,timeout,written", [(0, False, True), (1, False, False), (137, False, False), (0, True, False)])
def test_main_writes_only_after_a_clean_cli_run(tmp_path, returncode, timeout, written):
    run, ran = faked_cli(tmp_path, returncode, timeout)
    out = tmp_path / "fixture.json"
    code = main("claude", str(tmp_path / "scratch"), str(out), run=run)
    assert ran and out.exists() is written and (code == 0) is written
    if written:
        assert json.loads(out.read_text())["cli_version"] == "2.1.337"


# --- config values come from a closed vocabulary -------------------------------------------------------------

def test_a_known_config_value_is_kept_and_the_committed_shape_is_unchanged():
    body = {"thinking": {"type": "adaptive", "display": "omitted"}, "output_config": {"effort": "medium"},
            "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}}
    assert shape("POST", "/anthropic/v1/messages?beta=true", HEADERS, json.dumps(body).encode(), 200)["thinking"] == {
        "display": "omitted", "type": "adaptive"}
    committed = json.loads(next(__import__("pathlib").Path(__file__).with_name("fixtures").glob("cli-*.json")).read_text())
    for item in committed["requests"]:
        assert UNKNOWN not in json.dumps([item.get(k) for k in ("thinking", "output_config", "context_management")])


@pytest.mark.parametrize("config", [
    {"thinking": {"type": "adaptive", "mode": "x"}},  # an unknown key
    {"thinking": {"type": "adaptive", "mode": "omitted"}},  # an unknown key with a known value
    {"thinking": {"type": "secretlookingword"}},  # an identifier-shaped value outside the set
    {"output_config": {"effort": "my_private_note"}},
    {"context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "member_name"}]}},
    {"context_management": {"edits": [{"type": "other_edit", "keep": "all"}]}},
    {"context_management": {"tricks": []}},
    {"thinking": {"type": 5}}])
def test_an_unknown_key_or_value_is_marked_and_the_recorder_refuses_to_write(tmp_path, config):
    item = shape("POST", "/anthropic/v1/messages?beta=true", HEADERS, json.dumps(config).encode(), 200)
    assert UNKNOWN in json.dumps(item)
    out = tmp_path / "f.json"
    with pytest.raises(ValueError):
        write(out, "2.1.337", [item], [fake_side(item)], 44)
    assert not out.exists()
    with pytest.raises(ValueError):
        validate([item], "")


def test_structure_walks_a_value_against_its_allowed_set():
    assert structure({"effort": "high"}, {"effort": {"high"}}) == {"effort": "high"}
    assert structure({"effort": "low"}, {"effort": {"high"}}) == {"effort": UNKNOWN}
