"""Correction round 3 on fri #450 (Sol's review of 74b921a): each test is the witness for its item."""

import asyncio
import json
import logging
import sys
from types import SimpleNamespace

import aiohttp
import httpx
import pytest
from forge_fakes import BEARER, job_for, run
from test_forge_job import FIX, REPAIR_FROZEN, REPAIR_TEST, finish_of, unbundle
from test_forge_proxy import BODY, MESSAGES, mint, send, upstream_calls, worst_of

from fri_forge import proxy as proxy_module
from fri_forge.client import JobClient
from fri_forge.job import ProxyHandle, serve
from fri_forge.ledger import Ledger

RAW = json.dumps(BODY).encode()


@pytest.fixture
def w(world):
    return world()


# --- R3-1: an uncertain charge keeps its hold ------------------------------------------------------------

def test_timeout_keeps_the_durable_reservation(w, caplog):
    caplog.set_level(logging.INFO, logger="fri_forge.proxy")
    job_id = "aaaaaaaaaaaa"
    w.upstream.mode = "hang"

    assert send(w, "POST", MESSAGES, token=mint(job_id)).status_code == 502
    assert len(upstream_calls(w)) == 1
    events = [json.loads(line) for line in w.ledger_path.read_text().splitlines()]
    reserved = next(e["micros"] for e in events if e["ev"] == "reserve")
    assert reserved > 0
    assert w.ledger.totals(job_id).spent == reserved and w.ledger._open == {}
    assert Ledger(w.ledger_path).totals(job_id).spent == reserved  # and after a reload
    uncertain = [r.getMessage() for r in caplog.records if "billing_uncertain" in r.getMessage()]
    assert len(uncertain) == 1 and f"job={job_id}" in uncertain[0] and f"reserved={reserved}" in uncertain[0]


def test_a_connection_that_could_not_be_made_settles_zero(w, monkeypatch):
    async def refused(self, *args, **kwargs):
        raise aiohttp.ClientConnectorError(SimpleNamespace(ssl=None, host="upstream", port=443), OSError("refused"))
    monkeypatch.setattr(proxy_module.Proxy, "_send", refused)
    assert send(w, token=mint()).status_code == 502
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 0 and w.ledger._open == {}


def test_a_held_reservation_refuses_the_next_request_that_would_pass_the_cap(w):
    cap = worst_of(RAW) * 3 // 2
    w.upstream.mode = "hang"
    assert send(w, token=mint(cap=cap)).status_code == 502
    w.upstream.mode = "ok"
    reply = send(w, token=mint(cap=cap))
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "job_cap"
    assert len(upstream_calls(w)) == 1


# --- R3-2: every check sees the frozen bytes -------------------------------------------------------------

def test_each_check_sees_the_frozen_bytes(w, tmp_path):
    job = w.queue(job_for(w.sha, attempts=1))
    path = "src/fri/improve/note.txt"
    original = "Original documentation.\n"
    observed = tmp_path / "lint-input.txt"
    first = (sys.executable, "-c",
             f"from pathlib import Path; Path({path!r}).write_text('Formatted copy.\\n')")
    second = (sys.executable, "-c",
              f"from pathlib import Path; Path({str(observed)!r}).write_bytes("
              f"Path({path!r}).read_bytes())")
    client, cfg = w.forge({"build": [{"calls": 0, "edits": {path: original}}]},
                          check_commands={"tests": first, "lint": second})
    try:
        serve(client, cfg, once=True)
    finally:
        client.close()
    clone = unbundle(tmp_path, w, w.core.artifacts[job["id"]][0])
    assert run("git", "show", f"forge:{path}", cwd=clone) == original.strip()
    assert observed.read_text() == original


def test_the_repair_jobs_final_check_sees_the_frozen_bytes(w, tmp_path):
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",),
                          attempts=1))
    note, seen = "src/fri/improve/rules.py", tmp_path / "seen.log"
    # Inside a verification copy the command runs pytest, then logs the fix's bytes and breaks the file.
    tests = (sys.executable, "-c",
             "import os, subprocess, sys\nfrom pathlib import Path\n"
             f"p = Path({note!r})\n"
             "code = subprocess.call([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *sys.argv[1:]])\n"
             "if 'checked' in os.getcwd():\n"
             f"    open({str(seen)!r}, 'a').write(p.read_text() + '|')\n"
             "    p.write_text('def add_one(x):\\n    return x + 2\\n')\n"
             "sys.exit(code)")
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}},
                           "build": [{"edits": FIX}]},
                          check_commands={"tests": tests, "lint": (sys.executable, "-c", "pass")})
    try:
        serve(client, cfg, once=True)
    finally:
        client.close()
    done = finish_of(w, job)
    assert done["outcome"] == "candidate", done
    assert seen.read_text() == FIX[note] + "|" + FIX[note] + "|"  # the full run, then the frozen test's own run


# --- R3-4: a malformed claim reply doesn't end the worker -------------------------------------------------

@pytest.mark.parametrize("bad", [b"", b"{", b'{"id": 1}', b"[]", b'"x"'], ids=repr)
def test_worker_recovers_after_invalid_successful_claim(w, bad, caplog):
    cfg = w.forge({})[1]
    payloads, requests = iter([bad, b"null"]), []

    def claim(request):
        requests.append(request)
        return httpx.Response(200, content=next(payloads))

    client = JobClient("http://fake", BEARER, "forge/test", transport=httpx.MockTransport(claim))
    caplog.set_level(logging.INFO)
    try:
        serve(client, cfg, idle=0, once=True)
    finally:
        client.close()
    assert len(requests) == 2
    assert "claim failed" in caplog.text and "bad job field" not in caplog.text


# --- should-fix: the refusal is rechecked at admission ---------------------------------------------------

def test_a_request_still_reading_its_body_when_another_is_refused_reserves_nothing(w):
    token = mint()
    raw = RAW

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_body():
            yield raw[:10]
            started.set()
            await release.wait()
            yield raw[10:]
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=w.server.path)) as s:
            req = asyncio.create_task(s.post(w.proxy_url + MESSAGES, data=slow_body(), headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/json"}))
            await started.wait()
            await asyncio.sleep(0.2)  # its handler has passed the early check and is waiting on the body
            assert send(w, token=token, body={**BODY, "model": "claude-unknown"}).status_code == 403
            release.set()
            async with await req as resp:
                return resp.status, (await resp.json())["error"]["type"]
    assert asyncio.run(scenario()) == (403, "job_refused")
    assert upstream_calls(w) == [] and w.ledger.totals("aaaaaaaaaaaa").requests == 0


# --- should-fix: an unconfirmed remote close is reported -------------------------------------------------

@pytest.mark.parametrize("handler,expect", [
    (lambda request: httpx.Response(500), "status 500"),
    (lambda request: (_ for _ in ()).throw(httpx.ConnectError("secret-path-text")), "ConnectError"),
])
def test_an_unconfirmed_remote_close_is_logged_and_never_raises(handler, expect, caplog):
    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(handler))
    caplog.set_level(logging.INFO)
    handle.close()
    warnings = [r for r in caplog.records if r.name == "fri_forge.job" and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and expect in warnings[0].getMessage()
    assert "secret-path-text" not in caplog.text


def test_a_confirmed_remote_close_is_silent(caplog):
    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True})))
    caplog.set_level(logging.INFO)
    handle.close()
    assert [r for r in caplog.records if r.name.startswith("fri_forge")] == []
