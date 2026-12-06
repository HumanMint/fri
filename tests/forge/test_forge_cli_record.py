"""The CLI recorder writes only validated metadata (D-4b round 2): each route and query against the proxy's
allowlist, the version as N.N.N, and nothing at all otherwise. Nothing here runs the CLI."""

import json

import pytest
from cli_record import shape, structure, write

HEADERS = {"anthropic-version": "2023-06-01", "anthropic-beta": "claude-code-20250219,effort-2025-11-24"}
BODY = json.dumps({"model": "claude-sonnet-5-5", "max_tokens": 64, "stream": True, "tools": [{"name": "Read"}],
                   "system": [{"type": "text", "text": "UNIQUE-PROMPT-TEXT"}],
                   "messages": [{"role": "user", "content": [{"type": "text", "text": "UNIQUE-MEMBER-TEXT"}]}],
                   "thinking": {"type": "adaptive", "note": "free text with spaces"}}).encode()


def one(route="/anthropic/v1/messages?beta=true", method="POST"):
    return shape(method, route, HEADERS, BODY, 200)


def fake_side(item):
    return {**item, "route": item["route"][len("/anthropic"):]}


def test_valid_metadata_is_written_and_carries_no_text(tmp_path):
    out = tmp_path / "f.json"
    write(out, "2.1.337", [one()], [fake_side(one())], 44)
    text = out.read_text()
    assert json.loads(text)["cli_version"] == "2.1.337"
    assert "UNIQUE" not in text and "free text" not in text and '"<str>"' in text
    recorded = json.loads(text)["requests"][0]
    assert recorded["max_tokens"] == 64 and recorded["stream"] is True and recorded["body_bytes"] == len(BODY)
    assert recorded["tool_types"] == ["<absent>"] and recorded["system_blocks"] == ["text"]
    assert recorded["messages"] == [{"role": "user", "blocks": ["text"]}]


@pytest.mark.parametrize("version", ["2.1", "2.1.337 (Claude Code)", "v2.1.337", "2.1.337\n../../x", "latest", "", "2.1.x"])
def test_a_version_that_is_not_n_n_n_writes_nothing(tmp_path, version):
    out = tmp_path / "f.json"
    with pytest.raises(ValueError):
        write(out, version, [one()], [fake_side(one())], 44)
    assert not out.exists()


@pytest.mark.parametrize("route,method", [
    ("/anthropic/v1/messages?beta=false", "POST"), ("/anthropic/v1/messages?beta=true&x=1", "POST"),
    ("/anthropic/v1/messages?x=1", "POST"), ("/anthropic/v1/models", "POST"), ("/anthropic/v1/messages/batches", "POST"),
    ("/home/someone/secret?beta=true", "POST"), ("/anthropic/v1/messages?beta=true", "GET")])
def test_a_route_or_query_the_proxy_would_refuse_writes_nothing(tmp_path, route, method):
    out = tmp_path / "f.json"
    with pytest.raises(ValueError):
        write(out, "2.1.337", [one(route, method)], [], 44)
    assert not out.exists()
    with pytest.raises(ValueError):  # and the request the fake saw is held to the same allowlist
        write(out, "2.1.337", [], [fake_side(one(route, method))], 44)
    assert not out.exists()


@pytest.mark.parametrize("header,value", [("anthropic-version", "two thousand"), ("anthropic-version", "/home/x"),
                                          ("anthropic-beta", "has spaces, and text"), ("anthropic-beta", "/tmp/x")])
def test_the_two_header_values_written_down_must_look_like_what_they_are(tmp_path, header, value):
    out = tmp_path / "f.json"
    item = shape("POST", "/anthropic/v1/messages?beta=true", {**HEADERS, header: value}, BODY, 200)
    with pytest.raises(ValueError):
        write(out, "2.1.337", [item], [], 44)
    assert not out.exists()


def test_structure_keeps_config_and_drops_any_text():
    assert structure({"type": "adaptive", "budget": 3, "on": True, "note": "Some prose, here.", "Odd Key": "x"}) == {
        "type": "adaptive", "budget": 3, "on": True, "note": "<str>", "<key>": "x"}
