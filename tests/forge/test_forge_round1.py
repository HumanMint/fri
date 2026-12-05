"""Correction round 1 on fri #450: each test is the witness that failed before its fix."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import aiohttp
import pytest
from forge_fakes import job_for
from test_forge_job import FIX, HELPER, REPAIR_FROZEN, REPAIR_TEST, finish_of
from test_forge_proxy import BODY, MESSAGES, mint, send, upstream_calls

from fri_forge import __main__ as entry
from fri_forge import shortcuts
from fri_forge.gitpolicy import changed_in_checkout
from fri_forge.job import serve
from fri_forge.ledger import Ledger
from fri_forge.proxy import actual_cost, check_body, worst_case


@pytest.fixture
def w(world):
    return world()


def only_checks(**extra):
    quiet = (sys.executable, "-c", "pass")
    return {"check_commands": {"tests": quiet, "lint": quiet}, **extra}


# --- B-1: every string in the finish body is scrubbed ----------------------------------------------------

def test_the_token_never_reaches_the_finish_body_through_a_path_or_a_gate_reason(w):
    job = w.queue(job_for(w.sha, attempts=1))
    token = job["proxy_token"]
    client, cfg = w.forge({"build": [{"calls": 0, "edits": {f"src/fri/improve/{token}.bad": "x"}, "summary": "ok"}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and "[REDACTED]" in done["checks"]["gate"]
    assert token not in json.dumps(done)


def test_the_token_never_reaches_a_candidates_paths_or_stat(w):
    job = w.queue(job_for(w.sha))
    token = job["proxy_token"]
    name = f"src/fri/improve/{token}.py"
    client, cfg = w.forge({"build": [{"calls": 0, "edits": {name: "X = 1\n"}, "summary": "ok"}]}, **only_checks())
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and token not in json.dumps(done)
    assert done["candidate"]["paths"] == ["src/fri/improve/[REDACTED].py"]


# --- B-2 and D3: a torn ledger tail is cut off, and a short write is finished -----------------------------

def test_a_torn_tail_is_cut_off_so_the_next_write_starts_a_line(tmp_path):
    path = tmp_path / "ledger.jsonl"
    Ledger(path).reserve("aaaaaaaaaaaa", "2026-12", 500, 1)
    with open(path, "ab") as f:
        f.write(b'{"ev":"settle","id":')
    second = Ledger(path)
    assert second.totals("aaaaaaaaaaaa").spent == 500
    second.reserve("bbbbbbbbbbbb", "2026-12", 300, 2)
    third = Ledger(path)
    assert third.totals("bbbbbbbbbbbb").spent == 300 and third.totals("aaaaaaaaaaaa").spent == 500
    assert path.read_bytes().endswith(b"\n") and b'"id":{' not in path.read_bytes()


def test_a_short_write_is_finished_not_left_as_a_torn_line(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    ledger = Ledger(path)
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:5]))
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 500, 1)
    ledger.reserve("bbbbbbbbbbbb", "2026-12", 300, 2)
    monkeypatch.undo()
    reloaded = Ledger(path)
    assert reloaded.totals("aaaaaaaaaaaa").spent == 500 and reloaded.totals("bbbbbbbbbbbb").spent == 300


def test_a_write_that_makes_no_progress_breaks_the_ledger(tmp_path, monkeypatch):
    from fri_forge.ledger import LedgerError
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    with pytest.raises(LedgerError):
        ledger.reserve("aaaaaaaaaaaa", "2026-12", 500, 1)
    assert ledger.broken and ledger.totals("aaaaaaaaaaaa").spent == 0


# --- B-3: the prompt goes in once; the whole process group goes on a timeout or a withdrawal ----------------

def test_an_agent_that_outlasts_the_heartbeat_interval_still_finishes(w):
    job = w.queue(job_for(w.sha, attempts=1))

    def slow(job_, stage, attempt):
        return [sys.executable, "-c",
                "import os, sys, time; sys.stdin.read(); time.sleep(0.4); os.makedirs('src/fri/improve', exist_ok=True); "
                "open('src/fri/improve/ok.py', 'w').write('X = 1\\n'); print('done')"]
    client, cfg = w.forge({"build": []}, agent_command=slow, heartbeat_every=0.05, **only_checks())
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate" and done["summary"] == "done"
    assert [s for _, s in w.core.heartbeats].count("build") > 2  # it beat while it waited


def test_a_withdrawn_job_kills_the_agents_whole_process_group(w, tmp_path):
    job = w.queue(job_for(w.sha))
    pid_file = tmp_path / "orphan.pid"
    client, cfg = w.forge({"build": [{"calls": 0, "orphan": str(pid_file), "sleep": 30}]}, heartbeat_every=0.05)

    def withdraw():
        while not pid_file.exists():
            time.sleep(0.02)
        w.core.cancel = True
    threading.Thread(target=withdraw, daemon=True).start()
    serve(client, cfg, once=True)
    assert job["id"] not in w.core.finishes
    pid = int(pid_file.read_text())
    for _ in range(100):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        if not state or state.startswith("Z"):
            break
        time.sleep(0.05)
    assert not state or state.startswith("Z"), "the agent's own child outlived the job"


# --- B-4: a body that isn't shaped as the API says is refused, never a 500 ---------------------------------

@pytest.mark.parametrize("body", [
    {**BODY, "model": ["claude-sonnet-5-5"]}, {**BODY, "model": {"a": 1}}, {**BODY, "model": 5}, {**BODY, "model": None},
    {**BODY, "messages": ["hi"]}, {**BODY, "messages": "hi"}, {**BODY, "messages": [{"role": "user", "content": [1]}]},
    {**BODY, "messages": [{"role": "user", "content": [{"text": "no type"}]}]},
    {**BODY, "messages": [{"role": "user", "content": 5}]}, {**BODY, "system": [3]}, {**BODY, "system": 3},
    {**BODY, "tools": ["x"]},
])
def test_a_malformed_body_is_refused_not_a_server_error(w, body):
    reply = send(w, token=mint(), body=body)
    assert reply.status_code in (400, 403)
    assert upstream_calls(w) == []


# --- B-5: a job that is closed or expired while its body arrives spends nothing ----------------------------

def test_a_request_still_sending_its_body_when_the_job_closes_spends_nothing(w):
    token = mint("aaaaaaaaaaaa")
    payload = json.dumps(BODY).encode()

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_body():
            yield payload[:10]
            started.set()
            await release.wait()
            yield payload[10:]
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=w.server.path)) as s:
            req = asyncio.create_task(s.post(
                w.proxy_url + MESSAGES, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                data=slow_body()))
            await started.wait()
            await asyncio.sleep(0.05)
            async with s.post(w.proxy_url + "/close", headers={"Authorization": f"Bearer {token}"}) as c:
                assert c.status == 200
            release.set()
            async with await req as resp:
                return resp.status
    assert asyncio.run(scenario()) == 403
    assert upstream_calls(w) == [] and w.ledger.totals("aaaaaaaaaaaa").spent == 0


def test_a_token_that_expires_while_its_body_arrives_spends_nothing(w):
    token = mint("aaaaaaaaaaaa", ttl=1)
    payload = json.dumps(BODY).encode()

    async def scenario():
        started = asyncio.Event()

        async def slow_body():
            yield payload[:10]
            started.set()
            await asyncio.sleep(1.5)
            yield payload[10:]
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=w.server.path)) as s:
            async with s.post(w.proxy_url + MESSAGES, data=slow_body(), headers={
                    "Authorization": f"Bearer {token}", "Content-Type": "application/json"}) as resp:
                return resp.status
    assert asyncio.run(scenario()) == 401
    assert upstream_calls(w) == [] and w.ledger.totals("aaaaaaaaaaaa").spent == 0


# --- D2: only text-like content is priced by bytes; the real cost is what gets recorded ---------------------

IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 300}}


def body_with(content):
    return json.dumps({**BODY, "max_tokens": 1, "messages": [{"role": "user", "content": content}]}).encode()


def test_an_image_block_would_be_under_priced_by_bytes_and_so_is_refused(w):
    raw = body_with([IMAGE] * 20)
    assert check_body(raw, w.cfg, counting=False)[1] == "content_not_allowed: messages[0].content[0].type=image"
    assert actual_cost(w.cfg, "claude-sonnet-5-5", {"input_tokens": 32000, "output_tokens": 1}) > worst_case(
        w.cfg, "claude-sonnet-5-5", raw, 1)
    reply = send(w, token=mint(), content=raw, headers={"Content-Type": "application/json"}, body=None)
    assert reply.status_code == 403 and upstream_calls(w) == []


@pytest.mark.parametrize("block", [
    {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "x"}},
    {"type": "server_tool_use", "id": "t", "name": "web_search", "input": {}},
    {"type": "web_search_tool_result", "tool_use_id": "t", "content": []},
    {"type": "mcp_tool_use", "id": "t", "name": "n", "server_name": "s", "input": {}},
    {"type": "container_upload", "file_id": "f"}, {"type": "search_result", "source": "s", "title": "t", "content": []},
    {"type": "something_new"},
    {"type": "tool_result", "tool_use_id": "t", "content": [IMAGE]},
    {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "document"}]},
])
def test_content_that_isnt_text_like_is_refused_wherever_it_sits(w, block):
    for raw in (body_with([block]),
                json.dumps({**BODY, "system": [{"type": "text", "text": "s"}, block]}).encode()):
        reason = check_body(raw, w.cfg, counting=False)[1]
        assert reason.split(":")[0] in ("content_not_allowed", "bad_body")
    assert check_body(body_with([block]), w.cfg, counting=True)[1].split(":")[0] in ("content_not_allowed", "bad_body")


def test_text_like_content_passes(w):
    allowed = [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}},
               {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": "a.py"}},
               {"type": "tool_result", "tool_use_id": "t", "content": "file text"},
               {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": "x"}]},
               {"type": "tool_result", "tool_use_id": "t"},
               {"type": "thinking", "thinking": "hm", "signature": "s"}, {"type": "redacted_thinking", "data": "d"}]
    assert check_body(body_with(allowed), w.cfg, counting=False) == (1, None)
    assert check_body(json.dumps({**BODY, "system": [{"type": "text", "text": "s"}]}).encode(), w.cfg, False)[1] is None


def test_a_cost_above_the_reservation_is_recorded_in_full_and_logged(w, caplog):
    caplog.set_level(logging.INFO, logger="fri_forge.proxy")
    w.upstream.usage = (5000, 100)  # the real cost, 11,000, is far above this request's reservation
    token = mint(cap=11_500)
    assert send(w, token=token).status_code == 200
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 5000 * 2 + 100 * 10
    lines = [r.getMessage() for r in caplog.records if r.name == "fri_forge.proxy"]
    assert any(line.startswith("route=messages job=aaaaaaaaaaaa bound_exceeded") for line in lines)
    exceeded = next(line for line in lines if "bound_exceeded" in line)
    assert all(part.split("=")[0] in ("route", "job", "bound_exceeded", "worst", "actual") for part in exceeded.split())
    # The next request is refused against the true total.
    reply = send(w, token=token)
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "job_cap"


# --- item 8: a frozen test that now skips is not a passing repair -----------------------------------------

SKIPPING_TEST = ("import pytest\n\nfrom fri.improve.rules import add_one\n\n\ndef test_add_one():\n"
                 "    try:\n        value = add_one(1)\n    except NotImplementedError:\n"
                 "        pytest.skip('not today')\n    assert value == 2\n")


def test_a_repair_whose_frozen_test_is_skipped_does_not_pass(w):
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",),
                          attempts=1))
    cheat = {"src/fri/improve/rules.py": "def add_one(x):\n    raise NotImplementedError\n"}
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: SKIPPING_TEST}}, "build": [{"edits": cheat}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "failed" and "candidate" not in done
    assert done["checks"]["tests"] == "fail"


def test_a_repair_whose_frozen_test_really_passes_still_ships(w):
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",)))
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}}, "build": [{"edits": FIX}]})
    serve(client, cfg, once=True)
    assert finish_of(w, job)["outcome"] == "candidate"


# --- item 9: -z output is never stripped -----------------------------------------------------------------

def test_a_file_name_that_starts_with_a_space_keeps_it(tmp_path):
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                                  "--allow-empty", "-m", "t"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / " lead.py").write_text("x = 1\n")
    (tmp_path / "tail.py ").write_text("x = 1\n")
    assert changed_in_checkout(tmp_path) == [" lead.py", "tail.py "]


# --- items 10 and 13: queries ----------------------------------------------------------------------------

@pytest.mark.parametrize("path", [MESSAGES, MESSAGES + "/count_tokens"])
def test_the_clis_beta_query_is_forwarded_unchanged(w, path):
    body = BODY if path == MESSAGES else {"model": BODY["model"], "messages": BODY["messages"]}
    assert send(w, path=path + "?beta=true", token=mint(), body=body).status_code == 200
    assert w.upstream.queries == ["beta=true"] and w.upstream.violations == []


@pytest.mark.parametrize("path", [MESSAGES, MESSAGES + "/count_tokens"])
@pytest.mark.parametrize("query", ["?x=1", "?beta=false", "?beta=true&x=1", "?x=1&beta=true", "?beta=true&beta=true",
                                   "?beta", "?BETA=true"])
def test_any_other_query_on_a_model_route_is_refused(w, path, query):
    reply = send(w, path=path + query, token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "query_not_allowed"
    assert upstream_calls(w) == []


@pytest.mark.parametrize("method,path", [("GET", "/receipt?x=1"), ("POST", "/close?x=1"), ("POST", "/close?beta=true"),
                                         ("GET", "/receipt?beta=true"), ("POST", "/core/forge/claim?x=1"),
                                         ("POST", "/core/forge/jobs/aaaaaaaaaaaa/finish?x=1")])
def test_a_query_on_receipt_close_or_the_core_relay_is_refused(w, method, path):
    reply = send(w, method, path, token=mint(), body=None)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "not_allowed"
    assert w.upstream.requests == [] and w.ledger.totals("aaaaaaaaaaaa").closed is False


# --- item 14: what the CLI's retry logic reads comes back, streams aren't held ----------------------------------

RETRY_HEADERS = {"x-should-retry": "true", "retry-after": "7", "request-id": "req_synthetic",
                 "anthropic-ratelimit-requests-remaining": "0", "anthropic-ratelimit-tokens-reset": "2026-12-05T10:00:00Z"}


def test_the_retry_headers_and_an_error_body_come_back_unmodified(w):
    w.upstream.mode = "error"
    w.upstream.reply_headers = {**RETRY_HEADERS, "set-cookie": "a=b", "x-api-key": "nope", "x-other": "1"}
    reply = send(w, token=mint())
    assert reply.status_code == 529
    assert reply.json() == {"type": "error", "error": {"type": "overloaded_error"}}
    for name, value in RETRY_HEADERS.items():
        assert reply.headers[name] == value
    assert not {"set-cookie", "x-api-key", "x-other"} & set(reply.headers)


def test_the_retry_headers_come_back_on_a_success_too(w):
    w.upstream.reply_headers = RETRY_HEADERS
    reply = send(w, token=mint())
    assert reply.status_code == 200 and all(reply.headers[k] == v for k, v in RETRY_HEADERS.items())


def test_pings_reach_the_client_while_the_stream_is_still_open(w):
    w.upstream.mode = "pings"
    w.upstream.usage = (10, 40)
    seen = b""
    with w.http.stream("POST", MESSAGES, headers={"Authorization": f"Bearer {mint()}"},
                       json={**BODY, "stream": True}) as reply:
        chunks = reply.iter_raw()
        while b"ping" not in seen:
            seen += next(chunks)  # blocks (and times out) if the proxy holds the stream back
        assert b"message_stop" not in seen
        w.upstream.gate.set()
        seen += b"".join(chunks)
    assert b"message_stop" in seen
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 10 * 2 + 40 * 10


# --- item 15: the agent's environment ------------------------------------------------------------------

def test_the_agent_environment_turns_the_clis_telemetry_off(w, tmp_path):
    job = w.queue(job_for(w.sha))
    dump = tmp_path / "env.json"
    client, cfg = w.forge({"build": [{"edits": HELPER, "dump_env": str(dump)}]})
    serve(client, cfg, once=True)
    env = json.loads(dump.read_text())
    for name in ("DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                 "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL"):
        assert env[name] == "1", name
    assert "DISABLE_AUTOUPDATER" not in env and finish_of(w, job)["outcome"] == "candidate"


# --- item 11 -----------------------------------------------------------------------------------------

def test_the_deny_list_is_one_name_per_line_so_a_name_can_have_spaces(tmp_path):
    names = tmp_path / "deny.txt"
    names.write_text("Jane Doe\n  Sam Roe  \n\nplain\n")
    _, cfg = entry.forge_config({"FORGE_BEARER": "b", "FORGE_CORE_URL": "http://p/core", "FORGE_PROXY_URL": "http://p",
                                 "FORGE_DENY_NAMES_FILE": str(names), "FORGE_AGENT_UID": "10002"})
    assert cfg.deny_names == ("Jane Doe", "Sam Roe", "plain")
    assert shortcuts.check_spec({"title": "ask jane doe"}, cfg.deny_names) is not None


# --- item 12: concurrent requests against the caps ------------------------------------------------------

def worst_of(raw):
    return int(-(-(len(raw) * 2.5 + 100 * 10) // 1))


def fire(w, tokens, raw):
    def one(token):
        return w.http.post(MESSAGES, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                           content=raw).status_code
    with ThreadPoolExecutor(len(tokens)) as pool:
        return sorted(pool.map(one, tokens))


def test_concurrent_requests_cannot_pass_the_job_cap(w):
    raw = json.dumps(BODY).encode()
    w.upstream.delay = 1.0  # all six are in flight at once, each holding its reservation
    cap = 3 * worst_of(raw) + 10
    assert fire(w, [mint(cap=cap)] * 6, raw) == [200] * 3 + [402] * 3
    assert len(upstream_calls(w)) == 3 and w.ledger.totals("aaaaaaaaaaaa").spent <= cap
    assert w.ledger.totals("aaaaaaaaaaaa").cap_refusals == 3


def test_concurrent_jobs_cannot_pass_the_monthly_cap(world):
    raw = json.dumps(BODY).encode()
    w = world(monthly_cap=3 * worst_of(raw) + 10)
    w.upstream.delay = 1.0
    jobs = [f"{n:012x}" for n in range(6)]
    assert fire(w, [mint(j) for j in jobs], raw) == [200] * 3 + [402] * 3
    assert len(upstream_calls(w)) == 3 and sum(w.ledger.months.values()) <= 3 * worst_of(raw) + 10


# --- D1: the agent and every check run as the agent uid, each with its own empty HOME ----------------------

def test_every_stage_gets_its_own_empty_home(w, tmp_path):
    job = w.queue(job_for(w.sha))
    agent_log, check_log = tmp_path / "agent.json", tmp_path / "checks.jsonl"
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, os, subprocess, sys\n"
        "open(sys.argv[1], 'a').write(json.dumps({'home': os.environ['HOME'], 'tmpdir': os.environ['TMPDIR'], "
        "'listing': sorted(os.listdir(os.environ['HOME']))}) + '\\n')\n"
        "sys.exit(subprocess.call([sys.executable, '-m', 'ruff', 'check', '--no-cache', '.']))\n")
    client, cfg = w.forge({"build": [{"edits": HELPER, "home_log": str(agent_log), "touch_home": "planted"}]},
                          check_commands={"tests": (sys.executable, str(probe), str(check_log)),
                                          "lint": (sys.executable, str(probe), str(check_log))})
    serve(client, cfg, once=True)
    assert finish_of(w, job)["outcome"] == "candidate"
    agent = json.loads(agent_log.read_text())
    checks = [json.loads(line) for line in check_log.read_text().splitlines()]
    homes = [agent["home"], *(c["home"] for c in checks)]
    assert len(set(homes)) == 3  # one per stage
    assert [agent["listing"], *(c["listing"] for c in checks)] == [[], [], []]  # the agent's planted file isn't there
    assert all(c["tmpdir"] == c["home"] + "-tmp" for c in checks) and agent["tmpdir"] == agent["home"] + "-tmp"
    assert not any(Path(h).exists() or Path(h + "-tmp").exists() for h in homes)


def test_the_agent_and_every_check_are_launched_as_the_agent_uid(w, monkeypatch):
    job = w.queue(job_for(w.sha, kind="repair", frozen=[(REPAIR_FROZEN[0], "")], allowed=("src/fri/improve/",)))
    launched, chowns = [], []
    real = subprocess.Popen

    class Spy(real):
        def __init__(self, args, **kwargs):
            launched.append((list(args), {k: kwargs.pop(k) for k in ("user", "group", "extra_groups") if k in kwargs}))
            super().__init__(args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", Spy)
    monkeypatch.setattr(os, "lchown", lambda path, uid, gid: chowns.append((str(path), uid)))
    client, cfg = w.forge({"reproduce": {"edits": {REPAIR_FROZEN[0]: REPAIR_TEST}}, "build": [{"edits": FIX}]},
                          agent_uid=4242)
    serve(client, cfg, once=True)
    assert finish_of(w, job)["outcome"] == "candidate"
    ours = [(argv, who) for argv, who in launched if argv[0] == sys.executable]
    names = [" ".join(argv[1:3]) for argv, _ in ours]
    # The stand-in agent twice (reproduce, build); pytest and ruff for the baseline, the frozen run, the checks.
    assert sum("standin_cli" in n for n in names) == 2 and sum("-m pytest" in n for n in names) >= 3
    assert sum("-m ruff" in n for n in names) >= 2
    assert all(who == {"user": 4242, "group": 4242, "extra_groups": []} for _, who in ours)
    assert all(not who for argv, who in launched if argv[0] == "git")  # git, the gate and the commit stay the wrapper's
    # The tree was handed over without its .git, and taken back after every stage.
    handed = [p for p, uid in chowns if uid == 4242]
    assert handed and not [p for p in handed if ".git" in Path(p).parts]
    assert [p for p, uid in chowns if uid == os.geteuid()]


# --- loud refusals: the proxy names the field, and a job fails on the first one ---------------------------------

@pytest.mark.parametrize("body,reason", [
    ({**BODY, "tools": [{"name": "a"}, {"type": "custom", "name": "b"}, {"type": "web_search_20250305", "name": "w"}]},
     "tool_not_allowed: tools[2].type=web_search_20250305"),
    ({**BODY, "mcp_servers": [{"url": "https://example.invalid/UNIQUE-MEMBER-TEXT"}]}, "tool_not_allowed: mcp_servers"),
    ({**BODY, "tools": "x"}, "tool_not_allowed: tools=<str>"),
    ({**BODY, "tools": [5]}, "tool_not_allowed: tools[0]=<int>"),
    ({**BODY, "model": "claude-fable-9"}, "model_not_allowed: model=claude-fable-9"),
    ({**BODY, "model": "has spaces and UNIQUE-MEMBER-TEXT"}, "model_not_allowed: model=<str>"),
    ({**BODY, "model": ["claude-sonnet-5-5"]}, "model_not_allowed: model=<list>"),
    ({**BODY, "messages": [{"role": "user", "content": "ok"}, {"role": "user", "content": [IMAGE]}]},
     "content_not_allowed: messages[1].content[0].type=image"),
    ({**BODY, "messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "text", "text": "ok"}, IMAGE]}]}]},
     "content_not_allowed: messages[0].content[0].content[1].type=image"),
    ({**BODY, "system": [{"type": "text", "text": "s"}, {"type": "image"}]}, "content_not_allowed: system[1].type=image"),
    ({**BODY, "messages": ["UNIQUE-MEMBER-TEXT"]}, "bad_body: messages[0]=<str>"),
    ({**BODY, "max_tokens": "UNIQUE-MEMBER-TEXT"}, "bad_body: max_tokens=<str>"),
])
def test_a_refusal_names_the_field_and_the_class_of_its_value_never_the_text(w, body, reason):
    reply = send(w, token=mint(), body=body)
    error = reply.json()["error"]
    assert reply.status_code in (400, 403) and error["message"] == reason and error["type"] == reason.split(":")[0]
    assert "UNIQUE-MEMBER-TEXT" not in reply.text and upstream_calls(w) == []
    assert json.loads(send(w, "GET", "/refusals", token=mint(), body=None).text) == {"count": 1, "last": reason}


def test_a_query_refusal_names_the_query_and_a_plain_refusal_records_nothing(w):
    reply = send(w, path=MESSAGES + "?beta=false&x=1", token=mint(), body=BODY)
    assert reply.status_code == 403 and reply.json()["error"]["message"] == "query_not_allowed: query beta=false,x=1"
    assert send(w, "GET", "/anthropic/v1/models", token=mint("bbbbbbbbbbbb"), body=None).status_code == 403
    assert send(w, path=MESSAGES + "?x=1", body=BODY).status_code == 403  # no token: the plain refusal
    assert send(w, "GET", "/refusals", token=mint("bbbbbbbbbbbb"), body=None).json() == {"count": 0, "last": None}
    assert send(w, "GET", "/refusals", token=mint(), body=None).json()["count"] == 1
    assert send(w, "GET", "/refusals", body=None).status_code == 401


@pytest.mark.parametrize("extra,reason", [
    ({"body_extra": {"tools": [{"type": "web_search_20250305", "name": "w"}]}},
     "tool_not_allowed: tools[0].type=web_search_20250305"),
    ({"query": "?x=1"}, "query_not_allowed: query x=1"),
    ({"body_extra": {"model": "claude-fable-9"}}, "model_not_allowed: model=claude-fable-9"),
])
def test_a_job_whose_cli_sends_a_refused_field_ends_on_the_first_request_with_the_reason(w, extra, reason):
    job = w.queue(job_for(w.sha))
    client, cfg = w.forge({"build": [{"calls": 3, "edits": HELPER, **extra}]})
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and done["attempts"] == 1
    assert done["checks"]["gate"] == f"proxy refused a request: {reason}"
    assert w.ledger.totals(job["id"]).policy_refusals == 1 and upstream_calls(w) == []  # the second call never happened
    assert [s for _, s in w.core.heartbeats].count("agent") == 1  # and no second attempt


def test_a_refusal_during_a_long_stage_ends_it_at_the_next_beat(w):
    job = w.queue(job_for(w.sha))
    # A CLI that shrugs the 403 off and carries on working for half a minute.
    client, cfg = w.forge({"build": [{"calls": 1, "tolerate": True, "sleep": 30, "body_extra": {"mcp_servers": []}}]},
                          heartbeat_every=0.1)
    started = time.monotonic()
    serve(client, cfg, once=True)
    assert time.monotonic() - started < 20
    assert finish_of(w, job)["checks"]["gate"] == "proxy refused a request: tool_not_allowed: mcp_servers"
