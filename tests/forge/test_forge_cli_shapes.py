"""The proxy against what the real Claude Code CLI sends (D-4b).

`fixtures/cli-<version>.json` was recorded by `cli_record.py`: the real CLI, run once through the proxy to a
loopback fake API, with a generated job token and no real credential. It holds names and the two `anthropic-*`
header values only. These tests rebuild each recorded request with synthetic content and send it through the
proxy to the offline upstream, so they need no CLI and no network.
"""

import json
from pathlib import Path

import pytest
from cli_record import shape as shape_of
from forge_fakes import KEY, SECRET
from test_forge_proxy import mint, send

from fri_forge import token as tokens
from fri_forge.proxy import actual_cost, worst_case

FIXTURES = sorted(Path(__file__).with_name("fixtures").glob("cli-*.json"))
JOB = "c0ffee000000"
# A synthetic value for every top-level field the CLI sends that carries text. A field missing here fails the
# test, so a new CLI field is looked at rather than silently dropped from the replay. The sized and typed
# fields (max_tokens, stream, tools, system, messages, and the three config objects) come from the fixture.
SYNTHETIC = {"metadata": {"user_id": "synthetic"}}
FROM_FIXTURE = ("model", "max_tokens", "stream", "tools", "system", "messages", "thinking", "output_config",
                "context_management")
BLOCKS = {  # one synthetic block per recorded block type
    "text": {"type": "text", "text": "synthetic"},
    "tool_use": {"type": "tool_use", "id": "toolu_synthetic", "name": "Read", "input": {}},
    "tool_result": {"type": "tool_result", "tool_use_id": "toolu_synthetic", "content": "synthetic"},
    "thinking": {"type": "thinking", "thinking": "synthetic", "signature": "synthetic"}}
ADMISSION = ("body_keys", "body_bytes", "max_tokens", "stream", "tool_types", "tool_names", "system_blocks",
             "messages", "thinking", "output_config", "context_management", "model")


def content(kinds: list[str]):
    assert all(kind == "str" or kind in BLOCKS for kind in kinds), f"no synthetic block for {kinds}"
    return "synthetic" if kinds == ["str"] else [dict(BLOCKS[kind]) for kind in kinds]


def encode(body: dict) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()


def rebuild(shape: dict, **extra) -> dict:
    """The recorded request with synthetic text: the same fields, token limit, stream flag, tool and block types,
    and the same size in bytes (the first text block is padded to it)."""
    missing = set(shape["body_keys"]) - set(SYNTHETIC) - set(FROM_FIXTURE)
    assert not missing, f"the CLI sends fields the replay has no synthetic value for: {sorted(missing)}"
    body = {key: SYNTHETIC[key] for key in shape["body_keys"] if key in SYNTHETIC}
    body.update(model=shape["model"], max_tokens=shape["max_tokens"], stream=shape["stream"])
    for key in ("thinking", "output_config", "context_management"):
        if key in shape["body_keys"]:
            body[key] = shape[key]
    if "tools" in shape["body_keys"]:
        body["tools"] = [{"name": name, "description": "synthetic", "input_schema": {"type": "object", "properties": {}},
                          **({} if kind == "<absent>" else {"type": kind})}
                         for name, kind in zip(shape["tool_names"], shape["tool_types"], strict=True)]
    if shape["system_blocks"] is not None:
        body["system"] = content(shape["system_blocks"])
    body["messages"] = [{"role": m["role"], "content": content(m["blocks"])} for m in shape["messages"]]
    pad = shape["body_bytes"] - len(encode(body))
    assert pad >= 0, f"the synthetic request is {-pad} bytes over the recorded {shape['body_bytes']}"
    first = next(block for part in (body.get("system"), body["messages"][0]["content"]) if isinstance(part, list)
                 for block in part if block["type"] == "text")
    first["text"] += "x" * pad
    return {**body, **extra}


def headers(shape: dict) -> dict:
    return {"anthropic-version": shape["anthropic_version"], "anthropic-beta": shape["anthropic_beta"],
            "content-type": "application/json"}


def succeeded(reply, shape: dict) -> bool:
    """A stream is read to its `message_stop`; a reply to a request that didn't ask for one is a JSON message."""
    if shape["stream"]:
        return reply.status_code == 200 and b"message_stop" in reply.content
    return reply.status_code == 200 and b"message_stop" not in reply.content and reply.json()["type"] == "message"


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
            assert set(shape["tool_types"]) <= {"custom", "<absent>"} and "mcp_servers" not in shape["body_keys"]
        # The fake upstream saw the same request, with the proxy's key in place of the job token.
        assert [r["route"] for r in fixture["fake_received"]] == [r["route"][len("/anthropic"):] for r in model_requests(fixture)]
        assert all("x-api-key" in r["header_names"] and "authorization" not in r["header_names"]
                   for r in fixture["fake_received"])


@pytest.mark.parametrize("fixture,shape", cases())
def test_each_recorded_cli_request_passes_and_settles(w, fixture, shape):
    token = mint(JOB)
    reply = send(w, shape["method"], shape["route"], token=token, body=None, content=encode(rebuild(shape)),
                 headers=headers(shape))
    assert succeeded(reply, shape)
    (method, path, seen, _), = [r for r in w.upstream.requests if r[1].startswith("/a/")]
    seen = {k.lower(): v for k, v in seen.items()}
    assert (method, path) == ("POST", "/a" + shape["route"][len("/anthropic"):].partition("?")[0])
    assert seen["anthropic-version"] == shape["anthropic_version"] and seen["anthropic-beta"] == shape["anthropic_beta"]
    assert seen["x-api-key"] == KEY and "authorization" not in seen
    assert w.upstream.queries == [shape["route"].partition("?")[2]]
    receipt = send(w, "GET", "/receipt", token=token, body=None).json()
    assert tokens.verify_receipt(SECRET, receipt)
    # The settled charge: the price of the usage the upstream reported, not the reservation made at admission.
    paid = actual_cost(w.cfg, shape["model"], dict(zip(("input_tokens", "output_tokens"), w.upstream.usage)))
    assert receipt["spent_micros"] == paid < worst_case(w.cfg, shape["model"], encode(rebuild(shape)), shape["max_tokens"])
    assert receipt["requests"] == 1 and receipt["cap_refusals"] == 0
    assert send(w, "GET", "/refusals", token=token, body=None).json()["count"] == 0


def test_a_recording_with_stream_false_is_replayed_as_a_json_reply(w):
    _, shape = cases()[0].values
    shape = {**shape, "stream": False}
    reply = send(w, shape["method"], shape["route"], token=mint(JOB), body=None, content=encode(rebuild(shape)),
                 headers=headers(shape))
    assert b'"stream":false' in encode(rebuild(shape)) and succeeded(reply, shape)
    assert not succeeded(reply, {**shape, "stream": True})  # and the stream check would have refused it


@pytest.mark.parametrize("fixture,shape", cases())
def test_the_rebuilt_request_reproduces_every_value_admission_depends_on(fixture, shape):
    raw = encode(rebuild(shape))
    rebuilt = shape_of(shape["method"], shape["route"], {"anthropic-version": shape["anthropic_version"],
                                                          "anthropic-beta": shape["anthropic_beta"]}, raw)
    assert {key: rebuilt[key] for key in ADMISSION} == {key: shape[key] for key in ADMISSION}
    assert len(raw) == shape["body_bytes"] and rebuilt["max_tokens"] > 64 and rebuilt["stream"] is shape["stream"]
    for key in ("thinking", "output_config", "context_management"):  # a recorded placeholder is a value not reproduced
        assert "<str>" not in json.dumps(shape.get(key)), key


@pytest.mark.parametrize("fixture,shape", cases())
def test_a_cap_the_recorded_max_tokens_exceeds_refuses_the_rebuilt_request_as_it_would_the_real_one(w, fixture, shape):
    raw = encode(rebuild(shape))
    worst = worst_case(w.cfg, shape["model"], raw, shape["max_tokens"])
    reply = send(w, shape["method"], shape["route"], token=mint(JOB, cap=worst - 1), body=None, content=raw,
                 headers=headers(shape))
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "job_cap"
    assert [r for r in w.upstream.requests if r[1].startswith("/a/")] == []
    # The cap that fits the old synthetic 64-token request: only the recorded limit makes the difference.
    small = encode(rebuild(shape, max_tokens=64))
    assert worst_case(w.cfg, shape["model"], small, 64) <= worst - 1
    assert send(w, shape["method"], shape["route"], token=mint("bbbbbbbbbbbb", cap=worst), body=None, content=raw,
                headers=headers(shape)).status_code == 200


@pytest.mark.parametrize("fixture,shape", cases())
@pytest.mark.parametrize("extra,field,code", [
    ({"mcp_servers": [{"type": "url", "url": "https://example.invalid/mcp", "name": "x"}]}, "mcp_servers", "tool_not_allowed"),
    ({"tools": "web"}, "tools", "tool_not_allowed")])
def test_what_the_proxy_refuses_is_refused_inside_the_cli_shape(w, fixture, shape, extra, field, code):
    body = rebuild(shape)
    if extra.get("tools") == "web":  # a server-side tool next to the CLI's own custom ones
        extra = {"tools": body["tools"] + [{"type": "web_search_20250305", "name": "web_search"}]}
    token = mint(JOB)
    reply = send(w, shape["method"], shape["route"], token=token, body=None, content=encode({**body, **extra}),
                 headers=headers(shape))
    assert reply.status_code == 403 and reply.json()["error"]["type"] == code
    assert [r for r in w.upstream.requests if r[1].startswith("/a/")] == []
    assert send(w, "GET", "/refusals", token=token, body=None).json() == {"count": 1, "field": field, "code": code}
    # The first refusal ends the job: even the ordinary CLI request is refused after it, and never forwarded.
    again = send(w, shape["method"], shape["route"], token=token, body=None, content=encode(rebuild(shape)),
                 headers=headers(shape))
    assert again.status_code == 403 and again.json()["error"]["type"] == "job_refused"
    assert [r for r in w.upstream.requests if r[1].startswith("/a/")] == []
