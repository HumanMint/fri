"""Offline fakes for the forge tests: an upstream (model API and git over `git http-backend`), a job API,
and a trunk repository. Every key, token and secret here is generated at import time."""

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import aiohttp
import httpx
from aiohttp import web

from fri_forge import token as tokens

CAPS = ("SETUID", "SETGID", "CHOWN", "KILL")  # what the forge container keeps; see ops/forge/compose.yml
KEY = "canary-key-" + secrets.token_hex(16)
SECRET = secrets.token_bytes(32)
BEARER = "canary-bearer-" + secrets.token_hex(16)
GIT = ("git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")


class Server:
    """An aiohttp app on its own thread, so the synchronous forge can talk to it. On a Unix socket by
    default: the offline check denies TCP, even on loopback. `tcp=True` is for the one test that needs a
    real git client."""

    def __init__(self, app: web.Application, tcp: bool = False):
        self.loop = asyncio.new_event_loop()
        self.tcp = tcp
        self.dir = None if tcp else tempfile.mkdtemp(prefix="f")  # short: a Unix socket path is capped at ~100
        self.path = None if tcp else os.path.join(self.dir, "s")
        ready = threading.Event()

        def run():
            asyncio.set_event_loop(self.loop)
            self.runner = web.AppRunner(app)
            self.loop.run_until_complete(self.runner.setup())
            site = web.TCPSite(self.runner, "127.0.0.1", 0) if tcp else web.UnixSite(self.runner, self.path)
            self.loop.run_until_complete(site.start())
            if tcp:
                self.port = site._server.sockets[0].getsockname()[1]
            ready.set()
            self.loop.run_forever()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert ready.wait(10)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.tcp else "http://unix"

    def transport(self) -> httpx.HTTPTransport | None:
        return None if self.tcp else httpx.HTTPTransport(uds=self.path)

    def connector(self):
        return None if self.tcp else (lambda: aiohttp.UnixConnector(path=self.path))

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


class Upstream:
    """The model API and git host. Records every request; `violations` lists anything that must never
    happen: a request without the key, or one that carries a job token or the forge bearer."""

    def __init__(self, git_root: Path | None = None, forbidden: list[str] | None = None,
                 core: "Core | None" = None, tcp: bool = False):
        self.requests: list[tuple[str, str, dict, bytes]] = []
        self.violations: list[str] = []
        self.forbidden = forbidden if forbidden is not None else []
        self.git_root = git_root
        self.usage = (100, 50)
        self.mode = "ok"  # ok | hang | error | nousage | pings
        self.queries: list[str] = []
        self.reply_headers: dict[str, str] = {}
        self.delay = 0.0  # seconds a model request waits before it is answered
        self.gate = threading.Event()  # mode "pings": the stream resumes once this is set
        self.stream_split = True
        app = web.Application(client_max_size=10 * 1024 * 1024)
        app.router.add_route("POST", "/a/v1/messages", self.messages)
        app.router.add_route("POST", "/a/v1/messages/count_tokens", self.messages)
        app.router.add_route("*", "/g/{tail:.*}", self.git)
        if core:
            core.mount(app)
        self.server = Server(app, tcp)

    def _record(self, request: web.Request, body: bytes, keyed: bool = True) -> None:
        headers = dict(request.headers)
        self.requests.append((request.method, request.path, headers, body))
        self.queries.append(request.query_string)
        if keyed and headers.get("x-api-key") != KEY:
            self.violations.append(f"{request.path}: no key")
        if not keyed and KEY in json.dumps(headers):  # the coding key goes to the model API only
            self.violations.append(f"{request.path}: key sent to the git host")
        blob = json.dumps(headers) + body.decode("latin-1")
        self.violations += [f"{request.path}: carries {name}" for name in self.forbidden if name in blob]

    async def messages(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        self._record(request, body)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.mode == "hang":
            await asyncio.sleep(3)  # longer than the proxy's test timeout
        if self.mode == "error":
            return web.json_response({"type": "error", "error": {"type": "overloaded_error"}}, status=529,
                                     headers=self.reply_headers)
        want = json.loads(body)
        tokens_in, tokens_out = self.usage
        usage = {"input_tokens": tokens_in, "output_tokens": tokens_out}
        if request.path.endswith("count_tokens"):
            return web.json_response({"input_tokens": tokens_in}, headers=self.reply_headers)
        if want.get("stream") and self.mode == "pings":
            start = {"type": "message_start", "message": {"id": "m", "model": want["model"],
                                                          "usage": {"input_tokens": tokens_in, "output_tokens": 1}}}
            out = web.StreamResponse(headers={"Content-Type": "text/event-stream", **self.reply_headers})
            await out.prepare(request)
            await out.write(f"event: message_start\ndata: {json.dumps(start)}\n\n".encode()
                            + b'event: ping\ndata: {"type": "ping"}\n\n')
            while not self.gate.is_set():  # a quiet stretch with only pings, as a long tool call makes
                await asyncio.sleep(0.01)
            tail = [{"type": "message_delta", "delta": {}, "usage": {"output_tokens": tokens_out}},
                    {"type": "message_stop"}]
            await out.write("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in tail).encode())
            return out
        if want.get("stream"):
            events = [
                {"type": "message_start", "message": {"id": "m", "model": want["model"],
                                                      "usage": {"input_tokens": tokens_in, "output_tokens": 1}}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "message_delta", "delta": {}, "usage": {"output_tokens": tokens_out}},
                {"type": "message_stop"}]
            if self.mode == "nousage":
                events = events[:2]
            raw = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            out = web.StreamResponse(headers={"Content-Type": "text/event-stream", **self.reply_headers})
            await out.prepare(request)
            cut = len(raw) // 2 if self.stream_split else len(raw)
            await out.write(raw[:cut])
            await asyncio.sleep(0.01)
            await out.write(raw[cut:])
            return out
        reply = {"id": "m", "type": "message", "model": want["model"],
                 "content": [{"type": "text", "text": "ok"}], "usage": usage}
        if self.mode == "nousage":
            del reply["usage"]
        return web.json_response(reply, headers=self.reply_headers)

    async def git(self, request: web.Request) -> web.Response:
        body = await request.read()
        self._record(request, body, keyed=False)
        env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(self.git_root), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": "/" + request.match_info["tail"], "REQUEST_METHOD": request.method,
               "QUERY_STRING": request.query_string, "CONTENT_TYPE": request.headers.get("Content-Type", ""),
               "CONTENT_LENGTH": str(len(body)), "REMOTE_ADDR": "127.0.0.1",
               "HTTP_GIT_PROTOCOL": request.headers.get("Git-Protocol", "")}
        proc = await asyncio.create_subprocess_exec("git", "http-backend", env=env, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = await proc.communicate(body)
        head, _, payload = out.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if ": " in line)
        status = int(headers.pop("Status", "200 OK").split()[0])
        return web.Response(body=payload, status=status, content_type=headers.get("Content-Type", "text/plain"))


class Core:
    """A fake fri-core job API with the four I-10 routes, mounted on the upstream app. `finishes` is what the
    forge reported."""

    def __init__(self, jobs: list[dict]):
        self.jobs = list(jobs)
        self.heartbeats: list[tuple[str, str]] = []
        self.artifacts: dict[str, tuple[bytes, str]] = {}
        self.finishes: dict[str, dict] = {}
        self.cancel = False
        self.cancel_at: str | None = None  # withdraw only a heartbeat that names this stage
        self.claim_errors: list[int] = []  # statuses answered to the next claims, then the queue
        self.denied = 0

    def mount(self, app: web.Application) -> None:
        app.router.add_post("/forge/claim", self.claim)
        app.router.add_post("/forge/jobs/{id}/heartbeat", self.heartbeat)
        app.router.add_put("/forge/jobs/{id}/artifact", self.artifact)
        app.router.add_post("/forge/jobs/{id}/finish", self.finish)

    def _auth(self, request: web.Request) -> None:
        if request.headers.get("Authorization") != f"Bearer {BEARER}":
            self.denied += 1
            raise web.HTTPUnauthorized

    async def claim(self, request):
        self._auth(request)
        if self.claim_errors:
            return web.Response(status=self.claim_errors.pop(0))
        return web.json_response(self.jobs.pop(0) if self.jobs else None)

    async def heartbeat(self, request):
        self._auth(request)
        body = await request.json()
        self.heartbeats.append((request.match_info["id"], body["stage"]))
        return web.json_response({"ok": True, "cancel": self.cancel or body["stage"] == self.cancel_at})

    async def artifact(self, request):
        self._auth(request)
        body = await request.read()
        if hashlib.sha256(body).hexdigest() != request.headers["X-Sha256"]:
            raise web.HTTPBadRequest
        self.artifacts[request.match_info["id"]] = (body, request.headers["X-Sha256"])
        return web.json_response({"ok": True})

    async def finish(self, request):
        self._auth(request)
        self.finishes[request.match_info["id"]] = await request.json()
        return web.json_response({"ok": True})


def run(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_trunk(root: Path, files: dict[str, str]) -> str:
    """A bare `HumanMint/fri.git` under `root` with one commit of `files`; returns that commit's SHA."""
    bare = root / "HumanMint" / "fri.git"
    bare.mkdir(parents=True)
    run("git", "init", "-q", "--bare", cwd=bare)
    run("git", "config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    work = root / "seed"
    work.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=work)
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    run(*GIT, "add", "-A", cwd=work)
    run(*GIT, "commit", "-q", "-m", "trunk", cwd=work)
    run("git", "push", "-q", str(bare), "main", cwd=work)
    return run("git", "rev-parse", "HEAD", cwd=work)


TRUNK = {
    "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n[tool.ruff]\nline-length = 100\n',
    "src/fri/__init__.py": "",
    "src/fri/kernel/__init__.py": "VERSION = 1\n",
    "src/fri/kernel/KERNEL_PATHS": "src/fri/kernel/**\ntests/kernel/**\n",
    "src/fri/improve/__init__.py": "",
    "src/fri/improve/rules.py": "def add_one(x):\n    return x + 2\n",
    "tests/test_base.py": "def test_base():\n    assert True\n",
}


def job_for(sha: str, *, secret: bytes = SECRET, job_id: str | None = None, kind: str = "feature",
            spec: dict | None = None, allowed=("src/fri/improve/", "tests/improve/"), frozen=(),
            cap: int = 5_000_000, attempts: int = 3, minutes: int = 5, expires: int | None = None,
            repo: str = "fri") -> dict:
    import time
    job_id = job_id or secrets.token_hex(6)
    return {"id": job_id, "lease": "lease-" + job_id, "proposal": {"id": "p1", "revision": 1, "digest": "d" * 64},
            "repo": repo, "base_sha": sha, "kind": kind,
            "spec": spec or {"title": "add a helper", "repro": "none", "acceptance": "helper exists", "notes": ""},
            "allowed_paths": list(allowed), "frozen_tests": [{"path": p, "sha256": s} for p, s in frozen],
            "caps": {"usd_micros": cap, "minutes": minutes, "attempts": attempts},
            "proxy_token": tokens.mint(secret, job_id, cap, expires or int(time.time()) + 3600)}


def gone(pid: int, seconds: float = 10) -> bool:
    """True once no process has this pid (an orphan is reaped by init soon after it is killed)."""
    import time
    for _ in range(int(seconds / 0.05)):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False
