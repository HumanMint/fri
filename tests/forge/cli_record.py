"""Run the Claude Code CLI once through the forge's proxy to a loopback fake API, and record what it sent.

    uv run python tests/forge/cli_record.py <cli binary> <scratch dir inside the clone> <fixture path>

Not a test (CI has no CLI): it writes `fixtures/cli-<version>.json`, which `test_forge_cli_shapes.py` replays.
The CLI runs in an `env -i` environment with a fresh HOME and only a generated job token: no real credential
exists in it. The recorded shape holds names and the two `anthropic-*` header values, never a system prompt,
message text or any other header value. Nothing here touches the sweep helper or `run_job`.
"""

from __future__ import annotations

import asyncio
import json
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
from fri_forge.proxy import Proxy, ProxyConfig, Upstreams

TOOLS = "Read,Edit,Write,Glob,Grep"
JOB = "c0ffee000000"


def shape(method: str, raw_path: str, headers, body: bytes, status: int | None = None) -> dict:
    """What a request looks like with every value that could carry text left out."""
    try:
        parsed = json.loads(body) if body else {}
    except ValueError:
        parsed = {}
    parsed = parsed if isinstance(parsed, dict) else {}
    tools = [t for t in parsed.get("tools") or [] if isinstance(t, dict)]
    return {
        "method": method, "route": raw_path, "header_names": sorted(k.lower() for k in headers),
        "anthropic_version": headers.get("anthropic-version"), "anthropic_beta": headers.get("anthropic-beta"),
        "body_keys": sorted(parsed), "tool_types": sorted({t.get("type", "custom") for t in tools}),
        "tool_names": sorted(t["name"] for t in tools if isinstance(t.get("name"), str)),
        "model": parsed.get("model"), "stream": parsed.get("stream"), **({"status": status} if status else {})}


class Fake:
    """A scripted Anthropic API on loopback: a canned streamed reply, a count, and a record of what arrived."""

    def __init__(self):
        self.seen: list[dict] = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = Server(app, tcp=True)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        self.seen.append(shape(request.method, request.raw_path, {k.lower(): v for k, v in request.headers.items()}, body))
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


def main(binary: str, scratch: str, fixture: str) -> int:
    scratch_dir = Path(scratch).resolve()
    shutil.rmtree(scratch_dir, ignore_errors=True)
    home, work = scratch_dir / "home", scratch_dir / "work"
    home.mkdir(parents=True)
    work.mkdir()
    version = subprocess.run(["env", "-i", f"HOME={home}", "PATH=/usr/bin:/bin", binary, "--version"],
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
        run = subprocess.run(command, input="reply with the word ok", cwd=work, capture_output=True, text=True, timeout=120)
        print("cli exit", run.returncode, "| reply chars", len(run.stdout), "| stderr chars", len(run.stderr))
        receipt = ledger.totals(JOB)
        print("proxy saw", [(r["method"], r["route"], r["status"]) for r in proxied])
        print("fake saw", [(r["method"], r["route"]) for r in fake.seen])
    finally:
        proxy.stop()
        fake.server.stop()
    if not any(r["route"].startswith("/v1/messages") for r in fake.seen):
        print("STOP: the CLI never reached the fake; nothing recorded")
        return 1
    Path(fixture).write_text(json.dumps({"cli_version": version, "requests": proxied, "fake_received": fake.seen,
                                         "spent_micros": receipt.spent}, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    asyncio.set_event_loop(asyncio.new_event_loop())
    raise SystemExit(main(*sys.argv[1:4]))
