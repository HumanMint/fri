"""The egress proxy (D-forge §4): the only container with a route out, and the only holder of the coding key.

It checks a job token, matches an exact allowlist, reserves the request's worst case against the job cap
and the monthly sub-cap before forwarding, settles the real cost from the response's usage, and keeps
an fsync'd ledger. Logs carry a route name, job ID, status and cost: never a body, header, key or token.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

import aiohttp
from aiohttp import web

from . import token as tokens
from .ledger import Ledger, LedgerError

log = logging.getLogger("fri_forge.proxy")

REPOS = ("fri", "gene")
# No content-encoding: aiohttp decompresses a request body, so what is forwarded is plain.
_FORWARD = ("content-type", "accept", "user-agent", "git-protocol",
            "anthropic-version", "anthropic-beta")
_JOB_ROUTE = re.compile(r"/core/forge/jobs/[0-9a-f]{12}/(heartbeat|artifact|finish)")
_CORE_METHOD = {"heartbeat": "POST", "artifact": "PUT", "finish": "POST"}


@dataclass(frozen=True)
class Upstreams:
    anthropic: str = "https://api.anthropic.com"
    github: str = "https://github.com"
    core: str | None = None  # fri-core's outside listener, for the /core relay of the four I-10 routes


@dataclass(frozen=True)
class ProxyConfig:
    secret: bytes = field(repr=False)
    api_key: str = field(repr=False)
    prices: Mapping[str, tuple[float, float, float, float]]
    monthly_cap_micros: int
    models: frozenset[str] = frozenset({"claude-sonnet-5-5", "claude-opus-5-5"})
    upstream: Upstreams = Upstreams()
    max_body: int = 16 * 1024 * 1024
    upstream_timeout: float = 600
    clock: Callable[[], float] = time.time


def route(method: str, path: str, query: str, upstream: Upstreams) -> tuple[str, str] | None:
    """(route name, upstream URL) for an allowlisted method and path, else None. The only queries that pass:
    the Claude Code CLI's own `beta=true` on the two model routes (forwarded as it is), and the two fixed
    ones git's smart HTTP uses. Any other query, on any route, is refused."""
    exact = {("POST", "/anthropic/v1/messages"): ("messages", "/v1/messages"),
             ("POST", "/anthropic/v1/messages/count_tokens"): ("count", "/v1/messages/count_tokens")}
    if (method, path) in exact:
        name, tail = exact[(method, path)]
        return (name, upstream.anthropic + tail + ("?beta=true" if query else "")) if query in ("", "beta=true") else None
    git = re.fullmatch(r"/github/HumanMint/(fri|gene)\.git/(info/refs|git-upload-pack)", path)
    if git:
        if (method, git[2], query) in (("GET", "info/refs", "service=git-upload-pack"),
                                       ("POST", "git-upload-pack", "")):
            return "git", f"{upstream.github}/HumanMint/{git[1]}.git/{git[2]}" + (f"?{query}" if query else "")
        return None
    if query:
        return None
    if (method, path) == ("GET", "/receipt"):
        return "receipt", ""
    if (method, path) == ("GET", "/refusals"):
        return "refusals", ""
    if (method, path) == ("POST", "/close"):
        return "close", ""
    if upstream.core and (method, path) == ("POST", "/core/forge/claim"):
        return "core", upstream.core + path[len("/core"):]
    job = _JOB_ROUTE.fullmatch(path)
    if upstream.core and job and _CORE_METHOD[job[1]] == method:
        return "core", upstream.core + path[len("/core"):]
    return None


# What the Claude Code CLI's retry logic reads, passed back as the upstream sent it. Nothing else is.
_REPLY = ("x-should-retry", "retry-after", "request-id")


def reply_headers(upstream_headers, default_type: str) -> dict[str, str]:
    kept = {k: v for k, v in upstream_headers.items() if k.lower() in _REPLY or k.lower().startswith("anthropic-ratelimit-")}
    return {"Content-Type": upstream_headers.get("Content-Type", default_type), **kept}


def refuse(status: int, reason: str, message: str) -> web.Response:
    return web.json_response({"type": "error", "error": {"type": reason, "message": message}}, status=status)


# The provider adds input the request bytes don't show (the tool-use system prompt a tools request gets), so
# admission reserves this many input tokens on top of the bytes' bound.
INPUT_OVERHEAD_TOKENS = 2000
MAX_OUTPUT_TOKENS = 200_000  # a `max_tokens` outside 1..this is refused before it is priced
# What the wrapper learns of a refusal: names from these closed sets, never text from the request.
REFUSAL_FIELDS = frozenset({"body", "model", "tools", "mcp_servers", "messages", "system", "max_tokens", "query"})
REFUSAL_CODES = frozenset({"bad_body", "model_not_allowed", "tool_not_allowed", "content_not_allowed", "query_not_allowed"})
TEXT_LIKE = frozenset({"text", "tool_use", "tool_result", "thinking", "redacted_thinking"})
_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def describe(value) -> str:
    """A refused value as a reader can use it without it carrying text: a short identifier as it is, anything
    else (free text, a list, a number) as its class."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) else f"<{type(value).__name__}>"


def _content(content, allowed: frozenset[str], where: str) -> str | None:
    """None for content whose size in bytes bounds its size in tokens; else the reason. Image and document
    blocks are priced by pixels and pages, and the server-side tool blocks by their tools, so none is allowed."""
    if isinstance(content, str):
        return None
    if not isinstance(content, list):
        return f"bad_body: {where}=<{type(content).__name__}>"
    for i, block in enumerate(content):
        here = f"{where}[{i}]"
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            return f"bad_body: {here}=<{type(block).__name__}>" if not isinstance(block, dict) else f"bad_body: {here}.type"
        if block["type"] not in allowed:
            return f"content_not_allowed: {here}.type={describe(block['type'])}"
        if block["type"] == "tool_result" and block.get("content") is not None:
            problem = _content(block["content"], frozenset({"text"}), here + ".content")
            if problem:
                return problem
    return None


def check_body(raw: bytes, cfg: ProxyConfig, counting: bool) -> tuple[int, str | None]:
    """(max_tokens, None) for an acceptable messages body, else (0, "code: field=value class"). No server-side
    tools, no MCP, no content but text. The reason names the refused field and its value's class, never
    text from the body. The gateway docs advise passing `anthropic-*` body fields through; this proxy
    deliberately doesn't, for cost and egress control."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: JSON nested deeper than the interpreter allows
        return 0, "bad_body: not JSON"
    if not isinstance(body, dict):
        return 0, f"bad_body: body=<{type(body).__name__}>"
    model = body.get("model")
    if not isinstance(model, str) or model not in cfg.models:
        return 0, f"model_not_allowed: model={describe(model)}"
    tools = body.get("tools") or []
    if "mcp_servers" in body:
        return 0, "tool_not_allowed: mcp_servers"
    if not isinstance(tools, list):
        return 0, f"tool_not_allowed: tools=<{type(tools).__name__}>"
    for i, tool in enumerate(tools):
        if not isinstance(tool, dict):
            return 0, f"tool_not_allowed: tools[{i}]=<{type(tool).__name__}>"
        if tool.get("type", "custom") != "custom":
            return 0, f"tool_not_allowed: tools[{i}].type={describe(tool['type'])}"
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0, f"bad_body: messages=<{type(messages).__name__}>"
    for i, message in enumerate(messages):
        if not isinstance(message, dict):
            return 0, f"bad_body: messages[{i}]=<{type(message).__name__}>"
    problem = _content(body["system"], frozenset({"text"}), "system") if "system" in body else None
    for i, message in enumerate(messages):
        problem = problem or _content(message.get("content"), TEXT_LIKE, f"messages[{i}].content")
    if problem:
        return 0, problem
    if counting:
        return 0, None
    limit = body.get("max_tokens")
    if type(limit) is not int:
        return 0, f"bad_body: max_tokens=<{type(limit).__name__}>"  # a class only, whatever it holds
    if not 1 <= limit <= MAX_OUTPUT_TOKENS:
        return 0, "bad_body: max_tokens=<range>"
    return limit, None


def worst_case(cfg: ProxyConfig, model: str, raw: bytes, max_tokens: int) -> int:
    """Bytes bound the input tokens, plus the provider's own overhead; the dearest input price covers cache
    writes; output at max_tokens."""
    price_in, price_out, _, price_write = cfg.prices[model]
    return math.ceil((len(raw) + INPUT_OVERHEAD_TOKENS) * max(price_in, price_write) + max_tokens * price_out)


class UsageTap:
    """Reads usage out of a response as it streams past: a JSON body, or server-sent events."""

    def __init__(self, sse: bool):
        self.sse, self.buffer, self.usage, self.model = sse, b"", {}, ""
        self._closing = self._bad = False  # the closing usage event arrived; a priced counter wasn't a count

    @property
    def final(self) -> bool:
        """Usage is final only when the closing event arrived and every counter that is priced is a count."""
        return self._closing and not self._bad and "input_tokens" in self.usage and "output_tokens" in self.usage

    def feed(self, chunk: bytes) -> None:
        self.buffer += chunk
        if not self.sse:
            self.buffer = self.buffer[:8 * 1024 * 1024]
            return
        *lines, self.buffer = self.buffer.split(b"\n")
        for line in lines:
            if line.startswith(b"data:"):
                self._event(line[5:].strip())

    def end(self) -> None:
        if self.sse:
            if self.buffer.startswith(b"data:"):
                self._event(self.buffer[5:].strip())
        else:
            self._event(self.buffer)

    def _event(self, data: bytes) -> None:
        try:
            event = json.loads(data)
            if not isinstance(event, dict):
                return
            message = event.get("message") if event.get("type") == "message_start" else event
            if isinstance(message, dict) and message.get("model"):
                self.model = message["model"]
            usage = message.get("usage") if isinstance(message, dict) else None
            if event.get("type") == "message_delta":
                usage = event.get("usage")
                self._closing = isinstance(usage, dict) and "output_tokens" in usage
            elif not self.sse and isinstance(usage, dict):
                self._closing = "output_tokens" in usage
            if isinstance(usage, dict):
                for key in PRICED:
                    if key in usage:
                        if type(usage[key]) is int and usage[key] >= 0:
                            self.usage[key] = usage[key]
                        else:
                            self._bad = True
        except ValueError:
            pass


PRICED = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def actual_cost(cfg: ProxyConfig, model: str, usage: Mapping[str, int]) -> int:
    price_in, price_out, price_read, price_write = cfg.prices[model]
    return math.ceil(usage.get("input_tokens", 0) * price_in + usage.get("output_tokens", 0) * price_out
                     + usage.get("cache_read_input_tokens", 0) * price_read
                     + usage.get("cache_creation_input_tokens", 0) * price_write)


class Proxy:
    def __init__(self, cfg: ProxyConfig, ledger: Ledger, connector=None):
        """`connector` is a factory called inside the running loop (tests reach upstreams over a Unix socket)."""
        self.cfg, self.ledger, self.connector = cfg, ledger, connector
        self.session: aiohttp.ClientSession | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=self.cfg.max_body)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        app.on_cleanup.append(self._cleanup)
        return app

    async def _cleanup(self, _app) -> None:
        if self.session:
            await self.session.close()

    def _log(self, name: str, job: str, status, cost: int | None = None) -> None:
        log.info("route=%s job=%s status=%s cost=%s", name, job, status, cost)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        # The query as it was sent: what the request line holds, not what a parser makes of it.
        matched = route(request.method, request.path, request.raw_path.partition("?")[2], self.cfg.upstream)
        if matched is None:
            return self._not_allowed(request)
        name, url = matched
        if name == "core":  # fri-core authenticates the forge bearer itself; the proxy only relays
            return await self._relay(request, name, url, headers=("authorization", "content-type", "x-lease", "x-sha256"))
        if self.ledger.broken:
            return refuse(503, "ledger", "ledger unavailable")
        header = request.headers.get("Authorization", "")
        try:
            if not header.startswith("Bearer "):
                raise tokens.TokenError("missing")
            claims = tokens.verify(self.cfg.secret, header[7:],
                                   None if name in ("receipt", "refusals") else self.cfg.clock())
        except tokens.TokenError as exc:
            self._log(name, "-", 401)
            return refuse(401, "token_" + exc.reason, "token refused")
        job = claims.job
        if request.headers.get("X-Fri-Job", job) != job:
            self._log(name, job, 403)
            return refuse(403, "wrong_job", "token is for another job")
        if name == "refusals":  # what the wrapper reads to fail a job on its first policy refusal
            totals = self.ledger.totals(job)
            field, code = totals.first_policy or (None, None)
            return web.json_response({"count": totals.policy_refusals, "field": field, "code": code})
        if name == "receipt":
            totals = self.ledger.totals(job)
            return web.json_response(tokens.sign_receipt(self.cfg.secret, {
                "job_id": job, "spent_micros": totals.spent, "requests": totals.requests,
                "cap_refusals": totals.cap_refusals, "at": int(self.cfg.clock())}))
        if self.ledger.totals(job).closed:
            self._log(name, job, 403)
            return refuse(403, "job_finished", "job is finished")
        try:
            if name == "close":
                self.ledger.close(job, int(self.cfg.clock()))
                return web.json_response({"ok": True})
            if name == "git":
                return await self._relay(request, name, url, job=job, claims=claims)
            return await self._model(request, name, url, claims)
        except LedgerError:
            log.error("route=%s job=%s ledger failure", name, job)
            return refuse(503, "ledger", "ledger unavailable")

    def _policy(self, name: str, job: str, problem: str) -> web.Response:
        """A refusal for what the request asked, recorded for the wrapper and named for whoever reads it."""
        code = problem.partition(":")[0]
        named = re.match(r"[a-z_]+", problem.partition(": ")[2])
        self.ledger.refuse_policy(job, named[0] if named and named[0] in REFUSAL_FIELDS else "body",
                                  code if code in REFUSAL_CODES else "bad_body", int(self.cfg.clock()))
        self._log(name, job, 403)
        return refuse(400 if code == "bad_body" else 403, code, problem)

    def _not_allowed(self, request: web.Request) -> web.Response:
        """A request off the allowlist. One that is a model route with a query the CLI shouldn't send is named
        and recorded (when its token is good); everything else is the plain refusal."""
        if request.method == "POST" and request.path in ("/anthropic/v1/messages", "/anthropic/v1/messages/count_tokens"):
            header = request.headers.get("Authorization", "")
            try:
                claims = tokens.verify(self.cfg.secret, header[7:], self.cfg.clock()) if header.startswith("Bearer ") else None
            except tokens.TokenError:
                claims = None
            if claims and not self.ledger.totals(claims.job).closed and not self.ledger.broken:
                if self._job_refused("refused", claims.job):  # the first refusal is terminal, whatever follows it
                    return refuse(403, "job_refused", "an earlier request was refused")
                pairs = ",".join(f"{describe(k)}={describe(v)}" for k, v in list(request.query.items())[:3]) or "?"
                try:
                    return self._policy("refused", claims.job, f"query_not_allowed: query {pairs}")
                except LedgerError:
                    pass
        self._log("refused", "-", 403)
        return refuse(403, "not_allowed", "route not allowed")

    def _ended(self, name: str, claims: tokens.Claims) -> web.Response | None:
        """A refusal when the job has closed or its token expired, reading the clock now. A caller checks this
        again after anything slow (a body read, pricing) and acts on the answer with no await in between."""
        if self.ledger.totals(claims.job).closed:
            self._log(name, claims.job, 403)
            return refuse(403, "job_finished", "job is finished")
        if self.cfg.clock() >= claims.expires:
            self._log(name, claims.job, 401)
            return refuse(401, "token_expired", "token refused")
        return None

    def _job_refused(self, name: str, job: str) -> bool:
        if not self.ledger.totals(job).policy_refusals:
            return False
        self._log(name, job, 403)
        return True

    async def _model(self, request: web.Request, name: str, url: str, claims: tokens.Claims):
        cfg, job = self.cfg, claims.job
        if self._job_refused(name, job):  # the wrapper ends the job on the first; nothing more is forwarded
            return refuse(403, "job_refused", "an earlier request was refused")
        raw = await request.read()
        if ended := self._ended(name, claims):
            return ended
        max_tokens, problem = check_body(raw, cfg, counting=name == "count")
        if problem:
            return self._policy(name, job, problem)
        model = json.loads(raw)["model"]
        try:
            worst = 0 if name == "count" else worst_case(cfg, model, raw, max_tokens)
        except KeyError:  # an allowed model with no price: nothing to reserve against
            return self._policy(name, job, "bad_body: model")
        month = time.strftime("%Y-%m", time.gmtime(cfg.clock()))
        totals = self.ledger.totals(job)
        capped = ("job_cap" if totals.spent + worst > claims.cap_micros else
                  "monthly_cap" if self.ledger.months.get(month, 0) + worst > cfg.monthly_cap_micros else None)
        if capped:
            self.ledger.refuse_cap(job, int(cfg.clock()))
            self._log(name, job, 402)
            return refuse(402, capped, "spending cap")
        if ended := self._ended(name, claims):  # the clock moved while this was parsed and priced
            return ended
        if self._job_refused(name, job):  # another request was refused while this one's body was arriving
            return refuse(403, "job_refused", "an earlier request was refused")
        rid = self.ledger.reserve(job, month, worst, int(cfg.clock()))
        out, status = None, 502
        try:
            up = await self._send(request, url, raw, key=True)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if isinstance(exc, aiohttp.ClientConnectorError):  # the connection was never made: nothing left, nothing billed
                self.ledger.settle(rid, 0, int(cfg.clock()))
                self._log(name, job, 502, 0)
            else:  # the request may have reached the provider: the hold stays at the reserved amount
                self.ledger.settle(rid, worst, int(cfg.clock()))
                log.warning("route=%s job=%s billing_uncertain reserved=%d", name, job, worst)
                self._log(name, job, 502, worst)
            return refuse(502, "upstream", "upstream unavailable")
        cost, uncertain = worst, False
        try:
            async with up:
                status = up.status
                out = web.StreamResponse(status=status, headers=reply_headers(up.headers, "application/json"))
                await out.prepare(request)
                tap = UsageTap("event-stream" in up.headers.get("Content-Type", ""))
                async for chunk in up.content.iter_chunked(8192):
                    tap.feed(chunk)
                    await out.write(chunk)
                tap.end()
                if status >= 300:
                    cost = 0  # an error response isn't billed
                elif tap.final:
                    cost = actual_cost(cfg, tap.model if tap.model in cfg.prices else model, tap.usage)
                    if cost > worst:  # the byte bound was wrong: record the truth, so a later request is capped by it
                        log.warning("route=%s job=%s bound_exceeded worst=%d actual=%d", name, job, worst, cost)
                else:
                    uncertain = True  # a complete response with no usage in it
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionResetError):
            tap, uncertain = None, True  # a broken stream keeps the worst case unless the error status says it wasn't billed
        if uncertain and worst:
            log.warning("route=%s job=%s billing_uncertain reserved=%d", name, job, worst)
        try:
            self.ledger.settle(rid, 0 if name == "count" else cost, int(cfg.clock()))
        except LedgerError:  # the reservation is already durable and counts as spent on reload
            log.error("route=%s job=%s settlement not written", name, job)
        self._log(name, job, status, cost)
        if out is not None and tap is not None:
            await out.write_eof()  # after settlement: a client that has read to the end can fetch a final receipt
        return out if out is not None else refuse(502, "upstream", "upstream unavailable")

    async def _relay(self, request: web.Request, name: str, url: str, job: str = "-",
                     headers: tuple[str, ...] = _FORWARD, claims: tokens.Claims | None = None) -> web.StreamResponse:
        raw = await request.read()
        if claims and (ended := self._ended(name, claims)):  # the job may have ended while the body arrived
            return ended
        try:
            up = await self._send(request, url, raw, key=False, headers=headers)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            self._log(name, job, 502)
            return refuse(502, "upstream", "upstream unavailable")
        async with up:
            out = web.StreamResponse(status=up.status, headers={
                "Content-Type": up.headers.get("Content-Type", "application/octet-stream")})
            await out.prepare(request)
            try:
                async for chunk in up.content.iter_chunked(65536):
                    await out.write(chunk)
                await out.write_eof()
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionResetError):
                pass
            self._log(name, job, up.status)
            return out

    async def _send(self, request: web.Request, url: str, raw: bytes, *, key: bool,
                    headers: tuple[str, ...] = _FORWARD):
        if self.session is None:
            self.session = aiohttp.ClientSession(
                connector=self.connector() if self.connector else None, timeout=aiohttp.ClientTimeout(total=self.cfg.upstream_timeout))
        out = {k: v for k, v in request.headers.items() if k.lower() in headers}
        if key:  # the client's own auth is dropped; the key is added here and nowhere else
            out["x-api-key"] = self.cfg.api_key
        return await self.session.request(request.method, url, data=raw or None, headers=out,
                                          allow_redirects=False)
