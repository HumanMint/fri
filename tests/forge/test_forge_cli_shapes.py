"""The proxy against what the real Claude Code CLI sends (D-4b).

`fixtures/cli-<version>.json` was recorded by `cli_record.py`: the real CLI, run once through the proxy to a
loopback fake API, with a generated job token and no real credential. It holds names and the two `anthropic-*`
header values only. These tests rebuild each recorded request with synthetic content and send it through the
proxy to the offline upstream, so they need no CLI and no network.
"""

import json
from pathlib import Path

import pytest
from forge_fakes import KEY, SECRET
from test_forge_proxy import mint, send

from fri_forge import token as tokens

FIXTURES = sorted(Path(__file__).with_name("fixtures").glob("cli-*.json"))
JOB = "c0ffee000000"
# A synthetic value for every top-level field the CLI sends. A field missing here fails the test, so a new CLI
# field is looked at rather than silently dropped from the replay.
SYNTHETIC = {
    "model": None, "max_tokens": 64, "stream": True, "tools": None,
    "system": [{"type": "text", "text": "synthetic system"}],
    "messages": [{"role": "user", "content": [{"type": "text", "text": "synthetic prompt"}]}],
    "metadata": {"user_id": "synthetic"}, "thinking": {"type": "disabled"},
    "context_management": {"edits": []}, "output_config": {"effort": "high"}}


def rebuild(shape: dict, **extra) -> dict:
    missing = set(shape["body_keys"]) - set(SYNTHETIC)
    assert not missing, f"the CLI sends fields the replay has no synthetic value for: {sorted(missing)}"
    body = {key: SYNTHETIC[key] for key in shape["body_keys"]}
    body["model"] = shape["model"]
    if "tools" in body:
        body["tools"] = [{"name": name, "description": "synthetic", "input_schema": {"type": "object", "properties": {}}}
                         for name in shape["tool_names"]]
    return {**body, **extra}


def headers(shape: dict) -> dict:
    return {"anthropic-version": shape["anthropic_version"], "anthropic-beta": shape["anthropic_beta"],
            "content-type": "application/json"}


def model_requests(fixture: dict) -> list[dict]:
    return [r for r in fixture["requests"] if r["route"].startswith("/anthropic/")]


def cases():
    return [pytest.param(json.loads(path.read_text()), shape, id=f"{path.stem}:{shape['route']}")
            for path in FIXTURES for shape in model_requests(json.loads(path.read_text()))]


@pytest.fixture
def w(world):
    return world()


def test_a_fixture_exists_and_the_cli_defaults_are_ordinary():
    assert FIXTURES, "no recorded CLI fixture"
    for path in FIXTURES:
        fixture = json.loads(path.read_text())
        assert path.stem == "cli-" + fixture["cli_version"]
        assert model_requests(fixture) and all(r["status"] == 200 for r in model_requests(fixture))
        for shape in model_requests(fixture):  # what the proxy refuses is not among the CLI's defaults
            assert shape["tool_types"] == ["custom"] and "mcp_servers" not in shape["body_keys"]
        # The fake upstream saw the same request, with the proxy's key in place of the job token.
        assert [r["route"] for r in fixture["fake_received"]] == [r["route"][len("/anthropic"):] for r in model_requests(fixture)]
        assert all("x-api-key" in r["header_names"] and "authorization" not in r["header_names"]
                   for r in fixture["fake_received"])


@pytest.mark.parametrize("fixture,shape", cases())
def test_each_recorded_cli_request_passes_and_settles(w, fixture, shape):
    token = mint(JOB)
    reply = send(w, shape["method"], shape["route"], token=token, body=rebuild(shape), headers=headers(shape))
    assert reply.status_code == 200 and b"message_stop" in reply.content
    (method, path, seen, _), = [r for r in w.upstream.requests if r[1].startswith("/a/")]
    seen = {k.lower(): v for k, v in seen.items()}
    assert (method, path) == ("POST", "/a" + shape["route"][len("/anthropic"):].partition("?")[0])
    assert seen["anthropic-version"] == shape["anthropic_version"] and seen["anthropic-beta"] == shape["anthropic_beta"]
    assert seen["x-api-key"] == KEY and "authorization" not in seen
    assert w.upstream.queries == [shape["route"].partition("?")[2]]
    receipt = send(w, "GET", "/receipt", token=token, body=None).json()
    assert tokens.verify_receipt(SECRET, receipt)
    assert receipt["requests"] == 1 and receipt["spent_micros"] > 0 and receipt["cap_refusals"] == 0
    assert send(w, "GET", "/refusals", token=token, body=None).json()["count"] == 0


@pytest.mark.parametrize("fixture,shape", cases())
@pytest.mark.parametrize("extra,field,code", [
    ({"mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp", "name": "x"}]}, "mcp_servers", "tool_not_allowed"),
    ({"tools": "web"}, "tools", "tool_not_allowed")])
def test_what_the_proxy_refuses_is_refused_inside_the_cli_shape(w, fixture, shape, extra, field, code):
    body = rebuild(shape)
    if extra.get("tools") == "web":  # a server-side tool next to the CLI's own custom ones
        extra = {"tools": body["tools"] + [{"type": "web_search_20250305", "name": "web_search"}]}
    token = mint(JOB)
    reply = send(w, shape["method"], shape["route"], token=token, body={**body, **extra}, headers=headers(shape))
    assert reply.status_code == 403 and reply.json()["error"]["type"] == code
    assert [r for r in w.upstream.requests if r[1].startswith("/a/")] == []
    assert send(w, "GET", "/refusals", token=token, body=None).json() == {"count": 1, "field": field, "code": code}
    # The first refusal ends the job: even the ordinary CLI request is refused after it, and never forwarded.
    again = send(w, shape["method"], shape["route"], token=token, body=rebuild(shape), headers=headers(shape))
    assert again.status_code == 403 and again.json()["error"]["type"] == "job_refused"
    assert [r for r in w.upstream.requests if r[1].startswith("/a/")] == []
