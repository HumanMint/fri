"""Run the Claude Code CLI once through the forge's proxy to a loopback fake API, and record what it sent.

    uv run python tests/forge/cli_record.py <cli binary> <scratch dir inside the clone> <fixture path>

Not a test (CI has no CLI): it writes `fixtures/cli-<version>.json`, which `test_forge_cli_shapes.py` replays.
The CLI runs in an `env -i` environment with a fresh HOME and only a generated job token: no real credential
exists in it. The recorded shape holds names, sizes, types and the two `anthropic-*` header values, never a system prompt,
message text or any other header value; `write` refuses anything the proxy's allowlist wouldn't pass. Nothing here touches the sweep helper or `run_job`.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web
from forge_fakes import SECRET, Server

from fri_forge import shortcuts
from fri_forge import token as tokens
from fri_forge.ledger import Ledger
from fri_forge.proxy import Proxy, ProxyConfig, Upstreams, route

TOOLS = "Read,Edit,Write,Glob,Grep"
JOB = "c0ffee000000"


ENUM = re.compile(r"[a-z][a-z0-9_.-]{0,31}")  # a closed-enum-like word: config, never prose
VERSION = re.compile(r"\d+\.\d+\.\d+")
API_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}")
BETAS = re.compile(r"[a-z0-9-]+(,[a-z0-9-]+)*")


UNKNOWN = "<unknown>"  # what a key or value outside CONFIG becomes; `validate` refuses a shape that holds one
# The values the recorder may write down for each config field: a set of strings, `int`, a list of one spec, or a dict.
# Anything else in the CLI's request is not recorded, and the recorder refuses to write until a person adds it here.
CONFIG = {
    "thinking": {"type": {"adaptive", "enabled", "disabled"}, "display": {"omitted"}, "budget_tokens": int},
    "output_config": {"effort": {"low", "medium", "high"}},
    "context_management": {"edits": [{"type": {"clear_thinking_20251015"}, "keep": {"all"}}]}}


def structure(value, spec):
    """A config value as `spec` allows it: a string only if it is in the field's set, an unknown key or any
    other value as UNKNOWN. Never the text of a value outside the vocabulary."""
    if isinstance(spec, set):
        return value if isinstance(value, str) and value in spec else UNKNOWN
    if spec is int:
        return value if type(value) is int else UNKNOWN
    if isinstance(spec, list) and isinstance(value, list):
        return [structure(item, spec[0]) for item in value[:20]]
    if isinstance(spec, dict) and isinstance(value, dict):
        return {(k if k in spec else UNKNOWN): structure(v, spec.get(k)) for k, v in sorted(value.items())[:20]}
    return UNKNOWN


def block_types(content) -> list[str]:
    if isinstance(content, str):
        return ["str"]
    kinds = [b.get("type") if isinstance(b, dict) else None for b in content] if isinstance(content, list) else []
    return [k if isinstance(k, str) and ENUM.fullmatch(k) else "<type>" for k in kinds]


def shape(method: str, raw_path: str, headers, body: bytes, status: int | None = None) -> dict:
    """What a request looks like with every value that could carry text left out. What admission depends on
    (the token limit, the stream flag, the size, the tool and block types) is kept."""
    try:
        parsed = json.loads(body) if body else {}
    except ValueError:
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    tools = [t for t in parsed.get("tools") or [] if isinstance(t, dict)]
    messages = [m for m in parsed.get("messages") or [] if isinstance(m, dict)]
    return {
        "method": method, "route": raw_path, "header_names": sorted(k.lower() for k in headers),
        "anthropic_version": headers.get("anthropic-version"), "anthropic_beta": headers.get("anthropic-beta"),
        "body_keys": sorted(parsed), "body_bytes": len(body), "max_tokens": parsed.get("max_tokens"),
        "tool_types": [t["type"] if "type" in t else "<absent>" for t in tools],  # one per tool, in order
        "tool_names": [t["name"] for t in tools if isinstance(t.get("name"), str)],
        "system_blocks": block_types(parsed["system"]) if "system" in parsed else None,
        "messages": [{"role": m.get("role") if m.get("role") in ("user", "assistant") else "<role>",
                      "blocks": block_types(m.get("content"))} for m in messages],
        **{key: structure(parsed[key], spec) for key, spec in CONFIG.items() if key in parsed},
        "model": parsed.get("model"), "stream": parsed.get("stream"), **({"status": status} if status else {})}


def validate(shapes: list[dict], prefix: str) -> None:
    """Refuses a shape the proxy's allowlist would not pass: its route (method, path and query against the
    proxy's own rules), a 2xx status, the two header values written down, and config from the closed vocabulary.
    Raises ValueError; nothing is written then."""
    for item in shapes:
        if not (type(item.get("status")) is int and 200 <= item["status"] < 300):
            raise ValueError("a recorded response is not a 2xx")
        if UNKNOWN in json.dumps([item.get(key) for key in CONFIG]):
            raise ValueError("a recorded config field holds a key or value outside the allowed vocabulary")
        path, _, query = (prefix + item["route"]).partition("?")
        if route(item["method"], path, query, Upstreams()) is None:
            raise ValueError("a recorded request is off the proxy's allowlist")
        if not (isinstance(item["anthropic_version"], str) and API_VERSION.fullmatch(item["anthropic_version"])):
            raise ValueError("anthropic-version is not a date")
        if not (isinstance(item["anthropic_beta"], str) and BETAS.fullmatch(item["anthropic_beta"])):
            raise ValueError("anthropic-beta is not a list of names")


def write(fixture: Path, version: str, proxied: list[dict], seen: list[dict], spent: int) -> None:
    """The one place the fixture is written: only validated metadata, and nothing at all otherwise."""
    if not VERSION.fullmatch(version):
        raise ValueError("the CLI version is not N.N.N")
    validate(proxied, "")
    validate(seen, "/anthropic")
    fixture.write_text(json.dumps({"cli_version": version, "requests": proxied, "fake_received": seen,
                                   "spent_micros": spent}, indent=2, sort_keys=True) + "\n")


class Fake:
    """A scripted Anthropic API on loopback: a canned streamed reply, a count, and a record of what arrived."""

    def __init__(self):
        self.seen: list[dict] = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = Server(app, tcp=True)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        reply = await self.reply(request, body)
        self.seen.append(shape(request.method, request.raw_path, {k.lower(): v for k, v in request.headers.items()},
                               body, reply.status))
        return reply

    async def reply(self, request: web.Request, body: bytes) -> web.StreamResponse:
        if request.path.endswith("count_tokens"):
            return web.json_response({"input_tokens": 12})
        if request.path != "/v1/messages":
            return web.json_response({"type": "error", "error": {"type": "not_found_error"}}, status=404)
        want = json.loads(body)
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_fake", "type": "message", "role": "assistant", "model": want["model"], "content": [],
                "usage": {"input_tokens": 12, "output_tokens": 1}}}),
            ("ping", {"type": "ping"}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}),
            ("message_stop", {"type": "message_stop"})]
        if not want.get("stream"):
            return web.json_response({"id": "msg_fake", "type": "message", "role": "assistant", "model": want["model"],
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 12, "output_tokens": 2}})
        out = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await out.prepare(request)
        await out.write("".join(f"event: {n}\ndata: {json.dumps(e)}\n\n" for n, e in events).encode())
        return out


def main(binary: str, scratch: str, fixture: str, run=subprocess.run) -> int:
    """`run` is `subprocess.run`; a test passes a faked CLI runner."""
    scratch_dir = Path(scratch).resolve()
    shutil.rmtree(scratch_dir, ignore_errors=True)
    home, work = scratch_dir / "home", scratch_dir / "work"
    home.mkdir(parents=True)
    work.mkdir()
    version = run(["env", "-i", f"HOME={home}", "PATH=/usr/bin:/bin", binary, "--version"],
                  capture_output=True, text=True, timeout=60, check=True).stdout.split()[0]

    fake, proxied = Fake(), []
    cfg = ProxyConfig(secret=SECRET, api_key="test-key-" + secrets.token_hex(8), prices=shortcuts.PRICES,
                      monthly_cap_micros=100_000_000, upstream=Upstreams(anthropic=fake.server.url), upstream_timeout=30)
    ledger = Ledger(scratch_dir / "ledger.jsonl")
    app = Proxy(cfg, ledger).app()

    @web.middleware
    async def record(request, handler):  # what the CLI sent, and what the proxy answered
        body = await request.read()
        reply = await handler(request)
        proxied.append(shape(request.method, request.raw_path, {k.lower(): v for k, v in request.headers.items()},
                             body, reply.status))
        return reply

    app.middlewares.append(record)
    proxy = Server(app, tcp=True)
    job_token = tokens.mint(SECRET, JOB, 5_000_000, int(time.time()) + 3600)
    env = [f"HOME={home}", f"ANTHROPIC_BASE_URL={proxy.url}/anthropic", f"ANTHROPIC_AUTH_TOKEN={job_token}",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1", "DISABLE_AUTOUPDATER=1", "PATH=/usr/bin:/bin"]
    command = ["env", "-i", *env, binary, "-p", "--output-format", "text", "--model", "claude-sonnet-5-5",
               "--max-turns", "2", "--tools", TOOLS, "--allowedTools", TOOLS, "--permission-mode", "dontAsk"]
    try:
        try:
            done = run(command, input="reply with the word ok", cwd=work, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            done = None
        print("cli exit", done and done.returncode, "| reply chars", done and len(done.stdout), "| stderr chars", done and len(done.stderr))
        receipt = ledger.totals(JOB)
        print("proxy saw", [(r["method"], r["route"], r["status"]) for r in proxied])
        print("fake saw", [(r["method"], r["route"]) for r in fake.seen])
    finally:
        proxy.stop()
        fake.server.stop()
    if done is None or done.returncode != 0:
        print("STOP: the CLI timed out or exited non-zero; nothing recorded")
        return 1
    asked = [r for r in proxied if r["route"].startswith("/anthropic/v1/messages")]
    if not asked or [r["route"][len("/anthropic"):] for r in asked] != [r["route"] for r in fake.seen]:
        print("STOP: the fake did not see each request the CLI made; nothing recorded")
        return 1
    try:
        write(Path(fixture), version, proxied, fake.seen, receipt.spent)
    except ValueError as exc:
        print("STOP:", exc, "; nothing recorded")
        return 1
    return 0


if __name__ == "__main__":
    asyncio.set_event_loop(asyncio.new_event_loop())
    raise SystemExit(main(*sys.argv[1:4]))
