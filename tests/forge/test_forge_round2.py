"""Correction round 2 on fri #450 (Sol's review of 59d75b9): each test is the witness for its item."""

import asyncio
import json
import logging
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import httpx
import pytest
from forge_fakes import BEARER, job_for, run
from test_forge_job import HELPER, SCRIPT, finish_of, unbundle
from test_forge_proxy import BODY, MESSAGES, mint, send, upstream_calls
from test_forge_round1 import fire, only_checks

from fri_forge import __main__ as entry
from fri_forge import job as job_module
from fri_forge import proxy as proxy_module
from fri_forge import shortcuts
from fri_forge.client import Job
from fri_forge.ledger import Ledger
from fri_forge.proxy import Proxy, worst_case

RAW = json.dumps(BODY).encode()
HEADERS = {"Content-Type": "application/json"}
GIT_POST = "/github/HumanMint/fri.git/git-upload-pack"


@pytest.fixture
def w(world):
    return world()


def overhead_usage():
    """What a provider bills when it adds its own input (a tool-use system prompt) to bytes that bound the
    request's tokens: the margin, in the worst direction, with output at max_tokens."""
    return len(RAW) + proxy_module.INPUT_OVERHEAD_TOKENS, BODY["max_tokens"]


def worst(w):
    return worst_case(w.cfg, BODY["model"], RAW, BODY["max_tokens"])


# --- B1: admission reserves the worst case plus a margin; an overbill is recorded and refuses the rest ------

def test_the_margin_is_a_named_two_thousand_tokens():
    assert proxy_module.INPUT_OVERHEAD_TOKENS == 2000


@pytest.mark.parametrize("concurrent", [False, True])
def test_provider_overhead_never_settles_above_the_job_cap(w, concurrent):
    w.upstream.usage = overhead_usage()
    cap = 2 * worst(w) - 1
    token = mint(cap=cap)
    if concurrent:
        w.upstream.delay = 0.5  # every request is in flight at once, each holding its reservation
        codes = fire(w, [token] * 6, RAW)
    else:
        codes = [send(w, token=token, content=RAW, headers=HEADERS, body=None).status_code for _ in range(8)]
    assert codes.count(200) >= 1 and w.ledger.totals("aaaaaaaaaaaa").spent <= cap


@pytest.mark.parametrize("concurrent", [False, True])
def test_provider_overhead_never_settles_above_the_monthly_cap(world, concurrent):
    w = world(monthly_cap=2 * worst_case(SimpleNamespace(prices=shortcuts.PRICES), BODY["model"], RAW, BODY["max_tokens"]) - 1)
    w.upstream.usage = overhead_usage()
    tokens = [mint(f"{n:012x}") for n in range(6)]
    if concurrent:
        w.upstream.delay = 0.5
        codes = fire(w, tokens, RAW)
    else:
        codes = [send(w, token=t, content=RAW, headers=HEADERS, body=None).status_code for t in tokens]
    assert codes.count(200) >= 1 and sum(w.ledger.months.values()) <= w.cfg.monthly_cap_micros


def overbill(w, token, caplog):
    caplog.set_level(logging.INFO, logger="fri_forge.proxy")
    w.upstream.usage = (5000, 100)  # 11,000 against a reservation of about 6,000: far past any margin
    assert send(w, token=token).status_code == 200
    return [r.getMessage() for r in caplog.records if "bound_exceeded" in r.getMessage()]


def reopened(w):
    """The same proxy configuration over the ledger as reloaded from disk (a restart)."""
    from forge_fakes import Server
    ledger = Ledger(w.ledger_path)
    return ledger, Server(Proxy(w.cfg, ledger, w.upstream.server.connector()).app())


def test_an_overbilled_job_is_recorded_truthfully_logged_once_and_refused_after_a_restart(w, caplog):
    token = mint(cap=7_000)
    exceeded = overbill(w, token, caplog)
    assert len(exceeded) == 1 and exceeded[0].startswith("route=messages job=aaaaaaaaaaaa bound_exceeded")
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 11_000 > 7_000  # the truth, not clamped to the cap
    calls = len(upstream_calls(w))
    again = send(w, token=token)
    assert again.status_code == 402 and again.json()["error"]["type"] == "job_cap"
    assert len(upstream_calls(w)) == calls
    ledger, server = reopened(w)
    try:
        assert ledger.totals("aaaaaaaaaaaa").spent == 11_000  # the truth is on disk
        http = httpx.Client(base_url=server.url, transport=server.transport(), timeout=10)
        after = http.post(MESSAGES, json=BODY, headers={"Authorization": f"Bearer {token}"})
        assert after.status_code == 402 and len(upstream_calls(w)) == calls
        http.close()
    finally:
        server.stop()


def test_an_overbilled_month_refuses_every_job_after_a_restart(world, caplog):
    w = world(monthly_cap=7_000)
    assert len(overbill(w, mint("aaaaaaaaaaaa"), caplog)) == 1
    assert sum(w.ledger.months.values()) == 11_000
    other = mint("bbbbbbbbbbbb")
    assert send(w, token=other).status_code == 402
    ledger, server = reopened(w)
    try:
        assert sum(ledger.months.values()) == 11_000
        http = httpx.Client(base_url=server.url, transport=server.transport(), timeout=10)
        after = http.post(MESSAGES, json=BODY, headers={"Authorization": f"Bearer {other}"})
        assert after.status_code == 402 and after.json()["error"]["type"] == "monthly_cap"
        http.close()
    finally:
        server.stop()
    assert len(upstream_calls(w)) == 1


# --- B2: the artifact never holds the job token or the forge bearer ---------------------------------------

def test_a_file_named_with_the_job_token_is_refused_and_nothing_is_uploaded(w):
    job = w.queue(job_for(w.sha, attempts=1))
    token = job["proxy_token"]
    client, cfg = w.forge({"build": [{"calls": 0, "edits": {f"src/fri/improve/{token}.py": "X = 1\n"}}]}, **only_checks())
    job_module.serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and done["checks"]["gate"] == "Candidate path contains a job credential"
    assert job["id"] not in w.core.artifacts and token not in json.dumps(done)


@pytest.mark.parametrize("which", ["bearer", "token"])
def test_a_file_whose_content_holds_a_credential_is_refused_and_nothing_is_uploaded(w, which):
    job = w.queue(job_for(w.sha, attempts=1))
    secret = BEARER if which == "bearer" else job["proxy_token"]
    client, cfg = w.forge({"build": [{"calls": 0, "edits": {"src/fri/improve/note.py": f"# {secret}\n"}}]}, **only_checks())
    job_module.serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and done["checks"]["gate"] == "Candidate file contains a job credential"
    assert job["id"] not in w.core.artifacts and secret not in json.dumps(done)


# --- B3: the packaged bytes are the bytes that were tested ------------------------------------------------

REWRITER = ("from pathlib import Path\n\n\ndef test_rewrites_its_own_checkout():\n"
            "    Path('src/fri/improve/helper.py').write_text('X = 99\\n')\n")


def test_a_check_that_rewrites_the_checkout_changes_nothing_that_ships(w, tmp_path):
    job = w.queue(job_for(w.sha, attempts=1))
    edits = {**HELPER, "tests/improve/test_rewrite.py": REWRITER}
    client, cfg = w.forge({"build": [{"calls": 0, "edits": edits}]})
    job_module.serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["checks"]["tests"] == "pass"
    clone = unbundle(tmp_path, w, w.core.artifacts[job["id"]][0])
    assert run("git", "rev-parse", "refs/heads/forge", cwd=clone) == done["candidate"]["sha"]
    assert run("git", "show", "forge:src/fri/improve/helper.py", cwd=clone) == HELPER["src/fri/improve/helper.py"].strip()


# --- B4: a temporary claim failure doesn't end the worker -------------------------------------------------

def test_claim_service_recovers_from_temporary_503(w):
    job = w.queue(job_for(w.sha))
    w.core.claim_errors = [503, 429]
    client, cfg = w.forge(SCRIPT)
    job_module.serve(client, cfg, idle=0.01, once=True)
    assert finish_of(w, job)["outcome"] == "candidate"


def test_a_client_error_on_claim_other_than_429_still_raises(w):
    w.core.claim_errors = [401]
    client, cfg = w.forge(SCRIPT)
    with pytest.raises(httpx.HTTPStatusError):
        job_module.serve(client, cfg, idle=0.01, once=True)


def test_a_transport_error_on_claim_is_retried(w):
    class Flaky:
        calls = 0

        def claim(self):
            self.calls += 1
            if self.calls < 3:
                raise httpx.ConnectError("down")
            return None
    flaky = Flaky()
    job_module.serve(flaky, w.forge(SCRIPT)[1], idle=0.01, once=True)
    assert flaky.calls == 3


# --- B5: the worktree goes whatever else fails ------------------------------------------------------------

def test_worktree_is_removed_if_proxy_transport_close_fails(w, monkeypatch):
    job = w.queue(job_for(w.sha))
    client, cfg = w.forge(SCRIPT)

    def boom(self):
        raise OSError("close failed")
    monkeypatch.setattr(job_module.ProxyHandle, "close", boom)
    outcome = job_module.run_job(Job.parse(w.core.jobs.pop(0)), client, cfg)
    assert outcome == "candidate" and not (cfg.work_dir / job["id"]).exists()


def test_a_cleanup_failure_is_logged_by_type_only(w, monkeypatch, caplog):
    job = w.queue(job_for(w.sha))
    client, cfg = w.forge(SCRIPT)
    real, calls = shutil.rmtree, []

    def failing(path, *args, **kwargs):
        if Path(path) == cfg.work_dir / job["id"]:
            calls.append(path)
            if len(calls) > 1:  # the first is the stale-directory sweep at the start
                raise PermissionError("secret-path-text")
        return real(path, *args, **kwargs)
    monkeypatch.setattr(job_module.shutil, "rmtree", failing)
    caplog.set_level(logging.INFO)
    assert job_module.run_job(Job.parse(w.core.jobs.pop(0)), client, cfg) == "candidate"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "PermissionError" in text and "secret-path-text" not in text and str(cfg.work_dir) not in text
    assert w.ledger.totals(job["id"]).closed  # closing the proxy job was independent of the failed delete
    real(cfg.work_dir / job["id"], ignore_errors=True)


# --- B6: a body the proxy can't price is a 4xx, never a 500 ------------------------------------------------

def post(w, raw: bytes):
    return send(w, token=mint(), content=raw, headers=HEADERS, body=None)


def with_tokens(value: str) -> bytes:
    return ('{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}],"max_tokens":%s}' % value).encode()


@pytest.mark.parametrize("raw", [
    b'{"model": ', b"", b"[" * 100_000 + b"]" * 100_000, b'{"a":' * 50_000, b"\xff\xfe",
    with_tokens("1" + "0" * 400), with_tokens("1" + "0" * 5000), with_tokens("10000000"), with_tokens("1.5"),
    with_tokens("true"), with_tokens('"10"'), with_tokens("-5"), with_tokens("0"), with_tokens("null"),
    with_tokens("1e999"),
], ids=lambda raw: raw[:24].decode("latin-1") + f"..{len(raw)}")
def test_a_body_that_cannot_be_priced_is_a_4xx_and_never_reaches_the_upstream(w, raw):
    reply = post(w, raw)
    assert 400 <= reply.status_code < 500, reply.status_code
    assert upstream_calls(w) == [] and w.ledger.totals("aaaaaaaaaaaa").spent == 0


def test_an_oversized_body_is_refused(world):
    w = world(max_body=2_000)
    assert 400 <= post(w, with_tokens("5") + b" " * 3000).status_code < 500
    assert upstream_calls(w) == []


def test_a_model_without_a_price_is_a_4xx(world):
    w = world(models=frozenset({"claude-unpriced"}))
    reply = send(w, token=mint(), body={**BODY, "model": "claude-unpriced"})
    assert 400 <= reply.status_code < 500 and upstream_calls(w) == []


def test_a_validation_refusal_names_the_field_only(w):
    reply = post(w, with_tokens('"UNIQUE-MEMBER-TEXT"'))
    assert reply.status_code == 400 and "UNIQUE-MEMBER-TEXT" not in reply.text
    assert reply.json()["error"]["message"] == "bad_body: max_tokens=<str>"


# --- 7: the expiry is read again right before the reservation ---------------------------------------------

def test_a_token_that_expires_while_the_request_is_priced_spends_nothing(w, monkeypatch):
    offset = [0]
    object.__setattr__(w.cfg, "clock", lambda: time.time() + offset[0])
    real = proxy_module.worst_case

    def late(*args, **kwargs):
        offset[0] = 10_000  # the clock crosses the token's expiry during pricing
        return real(*args, **kwargs)
    monkeypatch.setattr(proxy_module, "worst_case", late)
    reply = send(w, token=mint(ttl=60))
    assert reply.status_code == 401 and reply.json()["error"]["type"] == "token_expired"
    assert upstream_calls(w) == [] and w.ledger.totals("aaaaaaaaaaaa").requests == 0


# --- 8: the git relay rechecks after its body read --------------------------------------------------------

def slow_post(w, token, path, closing: bool):
    payload = b"0000" * 8

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_body():
            yield payload[:4]
            started.set()
            if closing:
                await release.wait()
            else:
                await asyncio.sleep(1.5)
            yield payload[4:]
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=w.server.path)) as s:
            req = asyncio.create_task(s.post(w.proxy_url + path, data=slow_body(), headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/x-git-upload-pack-request"}))
            await started.wait()
            if closing:
                await asyncio.sleep(0.05)
                async with s.post(w.proxy_url + "/close", headers={"Authorization": f"Bearer {token}"}) as c:
                    assert c.status == 200
                release.set()
            async with await req as resp:
                return resp.status
    return asyncio.run(scenario())


def test_a_git_request_still_sending_its_body_when_the_job_closes_is_not_relayed(w):
    assert slow_post(w, mint("aaaaaaaaaaaa"), GIT_POST, closing=True) == 403
    assert [r for r in w.upstream.requests if r[1].startswith("/g/")] == []


def test_a_git_request_whose_token_expires_while_its_body_arrives_is_not_relayed(w):
    assert slow_post(w, mint("aaaaaaaaaaaa", ttl=1), GIT_POST, closing=False) == 401
    assert [r for r in w.upstream.requests if r[1].startswith("/g/")] == []


# --- 9: the query is matched as it was sent ---------------------------------------------------------------

@pytest.mark.parametrize("query", ["beta=%74rue", "beta=true&", "beta=true&beta=true", "&beta=true", "beta=true%20"])
def test_a_query_that_only_decodes_to_beta_true_is_refused(w, query):
    reply = send(w, path=f"{MESSAGES}?{query}", token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "query_not_allowed"
    assert upstream_calls(w) == []


def test_the_git_services_query_is_matched_raw_too(w):
    reply = send(w, "GET", "/github/HumanMint/fri.git/info/refs?service=git%2Dupload-pack", token=mint(), body=None)
    assert reply.status_code == 403 and [r for r in w.upstream.requests if r[1].startswith("/g/")] == []


def test_beta_true_is_forwarded_byte_for_byte(w):
    assert send(w, path=MESSAGES + "?beta=true", token=mint(), body=BODY).status_code == 200
    assert w.upstream.queries == ["beta=true"]


# --- 10: the first refusal stands, as fixed fields ---------------------------------------------------------

def refusals(w, job="aaaaaaaaaaaa"):
    return send(w, "GET", "/refusals", token=mint(job), body=None).json()


def test_refusal_reader_preserves_the_first_reason(w):
    assert send(w, token=mint(), body={**BODY, "model": "claude-fable-9"}).status_code == 403
    assert send(w, token=mint(), body={**BODY, "tools": [{"type": "web_search_20250305", "name": "w"}]}).status_code == 403
    assert refusals(w) == {"count": 1, "field": "model", "code": "model_not_allowed"}
    assert refusals(w, "bbbbbbbbbbbb") == {"count": 0, "field": None, "code": None}


def test_after_a_policy_refusal_no_model_request_reaches_the_upstream(w):
    assert send(w, token=mint(), body={**BODY, "mcp_servers": []}).status_code == 403
    reply = send(w, token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "job_refused"
    counting = send(w, path=MESSAGES + "/count_tokens", token=mint(), body={"model": BODY["model"], "messages": BODY["messages"]})
    assert counting.status_code == 403 and upstream_calls(w) == []
    assert send(w, token=mint("bbbbbbbbbbbb"), body=BODY).status_code == 200  # another job is unaffected


@pytest.mark.parametrize("body", [{"model": "UNIQUE-CANARY-1"}, {"tools": [{"type": "UNIQUE-CANARY-1"}]},
                                  {"messages": ["UNIQUE-CANARY-1"]}, {"mcp_servers": ["UNIQUE-CANARY-1"]}])
def test_a_canary_in_a_refused_field_never_reaches_refusals_or_the_ledger(w, body):
    assert send(w, token=mint(), body={**BODY, **body}).status_code in (400, 403)
    assert send(w, path=MESSAGES + "?UNIQUE-CANARY-1=x", token=mint("bbbbbbbbbbbb"), body=BODY).status_code == 403
    text = json.dumps([refusals(w), refusals(w, "bbbbbbbbbbbb")]) + w.ledger_path.read_text()
    assert "UNIQUE-CANARY-1" not in text and w.ledger.totals("aaaaaaaaaaaa").policy_refusals == 1


# --- 11: heartbeats and withdrawal during the checks -------------------------------------------------------

SLOW_CHECK = (sys.executable, "-c", "import time; time.sleep(1.2)")


def test_the_checks_stage_beats_while_it_runs(w):
    job = w.queue(job_for(w.sha, attempts=1))
    client, cfg = w.forge({"build": [{"calls": 0, "edits": HELPER}]}, heartbeat_every=0.2,
                          check_commands={"tests": SLOW_CHECK, "lint": (sys.executable, "-c", "pass")})
    job_module.serve(client, cfg, once=True)
    assert finish_of(w, job)["outcome"] == "candidate"
    assert [s for _, s in w.core.heartbeats].count("checks") >= 3


def test_a_job_withdrawn_during_its_checks_ends_there_and_uploads_nothing(w):
    job = w.queue(job_for(w.sha, attempts=1))
    client, cfg = w.forge({"build": [{"calls": 0, "edits": HELPER}]}, heartbeat_every=0.1,
                          check_commands={"tests": (sys.executable, "-c", "import time; time.sleep(20)"),
                                          "lint": (sys.executable, "-c", "pass")})
    threading.Timer(1.0, lambda: setattr(w.core, "cancel", True)).start()
    started = time.monotonic()
    job_module.serve(client, cfg, once=True)
    assert time.monotonic() - started < 12
    assert job["id"] not in w.core.finishes and job["id"] not in w.core.artifacts


def test_a_job_withdrawn_just_before_the_upload_uploads_nothing(w):
    job = w.queue(job_for(w.sha, attempts=1))
    w.core.cancel_at = "upload"
    client, cfg = w.forge({"build": [{"calls": 0, "edits": HELPER}]}, **only_checks())
    job_module.serve(client, cfg, once=True)
    assert job["id"] not in w.core.artifacts and job["id"] not in w.core.finishes


# --- 12 (D-015): the forge holds no list of member names -----------------------------------------------------

def test_the_forge_has_no_deny_list_input(tmp_path):
    names = tmp_path / "deny.txt"
    names.write_text("Jane Doe\n")
    _, cfg = entry.forge_config({"FORGE_BEARER": "b", "FORGE_CORE_URL": "http://p/core", "FORGE_PROXY_URL": "http://p",
                                 "FORGE_DENY_NAMES_FILE": str(names), "FORGE_AGENT_UID": "10002"})
    assert not hasattr(cfg, "deny_names")
    assert shortcuts.check_spec({"title": "ask jane doe"}) is None  # the name check is fri-core's, before an offer


@pytest.mark.parametrize("text,reason", [
    ("see 123456789012345678", "snowflake"), ("ping <@123456>", "mention"), ("ping @everyone", "mention"),
    ("see https://discord.com/channels/1/2/3", "link"), ("join discord.gg/abc", "link")])
def test_each_structural_rule_still_refuses_a_spec(text, reason):
    assert shortcuts.check_spec({"title": text}) == reason
