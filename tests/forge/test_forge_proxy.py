import json
import logging
import os
import time
from types import SimpleNamespace

import pytest
from forge_fakes import KEY, SECRET

from fri_forge import shortcuts
from fri_forge import token as tokens
from fri_forge.proxy import worst_case

BODY = {"model": "claude-sonnet-5-5", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
MESSAGES = "/anthropic/v1/messages"


def worst_of(raw):
    return worst_case(SimpleNamespace(prices=shortcuts.PRICES), BODY["model"], raw, BODY["max_tokens"])


def mint(job="aaaaaaaaaaaa", cap=5_000_000, ttl=3600, secret=SECRET):
    return tokens.mint(secret, job, cap, int(time.time()) + ttl)


def send(w, method="POST", path=MESSAGES, token=None, body=BODY, headers=None, content=None):
    headers = dict(headers or {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    kwargs = {"content": content} if content is not None else {"json": body} if body is not None else {}
    return w.http.request(method, path, headers=headers, **kwargs)


def upstream_calls(w):
    return [r for r in w.upstream.requests if r[1].startswith("/a/")]


@pytest.fixture
def w(world):
    return world()


# --- refusals, each before the upstream sees anything ---------------------------------------------------

def test_no_token_is_refused(w):
    assert send(w).status_code == 401
    assert send(w, headers={"Authorization": "Basic abc"}).status_code == 401
    assert upstream_calls(w) == []


def test_a_bad_hmac_is_refused(w):
    forged = mint(secret=b"x" * 32)
    reply = send(w, token=forged)
    assert reply.status_code == 401 and reply.json()["error"]["type"] == "token_signature"
    body, _, sig = mint().partition(".")
    assert send(w, token=body + "." + ("B" if sig[0] != "B" else "C") + sig[1:]).status_code == 401
    assert send(w, token="not-a-token").json()["error"]["type"] == "token_malformed"
    assert upstream_calls(w) == []


def test_an_expired_token_is_refused(w):
    reply = send(w, token=mint(ttl=-5))
    assert reply.status_code == 401 and reply.json()["error"]["type"] == "token_expired"
    assert upstream_calls(w) == []


def test_a_finished_job_is_refused(w):
    token = mint()
    assert send(w, token=token).status_code == 200
    assert send(w, "POST", "/close", token=token, body=None).status_code == 200
    reply = send(w, token=token)
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "job_finished"
    assert len(upstream_calls(w)) == 1
    assert send(w, "GET", "/receipt", token=token, body=None).status_code == 200  # the receipt outlives the job


def test_one_jobs_token_cannot_spend_as_another(w):
    a, b = mint("aaaaaaaaaaaa"), mint("bbbbbbbbbbbb")
    assert send(w, token=a, headers={"X-Fri-Job": "bbbbbbbbbbbb"}).status_code == 403
    # Job B's identity with A's signature is a forgery, not a spend.
    body_b, _, _ = b.partition(".")
    _, _, sig_a = a.partition(".")
    assert send(w, token=f"{body_b}.{sig_a}").status_code == 401
    assert upstream_calls(w) == []
    assert send(w, token=a).status_code == 200
    spent = lambda t: send(w, "GET", "/receipt", token=t, body=None).json()["spent_micros"]  # noqa: E731
    assert spent(a) > 0 and spent(b) == 0


def test_a_request_over_the_job_cap_is_refused_before_forwarding(w):
    raw = json.dumps(BODY).encode()
    worst = worst_of(raw)
    token = mint(cap=worst - 1)
    reply = send(w, token=token, content=raw, headers={"Content-Type": "application/json"}, body=None)
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "job_cap"
    assert upstream_calls(w) == []
    assert send(w, "GET", "/receipt", token=token, body=None).json()["cap_refusals"] == 1
    exact = send(w, token=mint(cap=worst), content=raw, headers={"Content-Type": "application/json"}, body=None)
    assert exact.status_code == 200


def test_a_request_over_the_monthly_cap_is_refused_before_forwarding(world):
    w = world(monthly_cap=1000)
    reply = send(w, token=mint())
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "monthly_cap"
    assert upstream_calls(w) == []


def test_the_monthly_cap_counts_every_job_this_month(world):
    w = world(monthly_cap=worst_of(json.dumps(BODY).encode()) + 1_000)  # room for two settlements of 700, then no third reservation
    assert send(w, token=mint("aaaaaaaaaaaa")).status_code == 200  # settles at 700
    assert send(w, token=mint("bbbbbbbbbbbb")).status_code == 200
    reply = send(w, token=mint("cccccccccccc"))
    assert reply.status_code == 402 and reply.json()["error"]["type"] == "monthly_cap"
    assert len(upstream_calls(w)) == 2


@pytest.mark.parametrize("method,path", [
    ("GET", MESSAGES), ("PUT", MESSAGES), ("POST", "/anthropic/v1/complete"), ("POST", "/anthropic/v1/messages/batches"),
    ("POST", "/anthropic/v1/messages/../models"), ("POST", "/http://evil.example/v1/messages"),
    ("POST", "//evil.example/anthropic/v1/messages"), ("GET", "/"), ("GET", "/anthropic/v1/models"),
    ("POST", "/github/HumanMint/fri.git/git-receive-pack"),
    ("GET", "/github/HumanMint/fri.git/info/refs?service=git-receive-pack"),
    ("GET", "/github/HumanMint/fri.git/info/refs"),
    ("GET", "/github/HumanMint/fri.git/info/refs?service=git-upload-pack&x=1"),
    ("GET", "/github/HumanMint/other.git/info/refs?service=git-upload-pack"),
    ("GET", "/github/Someone/fri.git/info/refs?service=git-upload-pack"),
    ("GET", "/github/HumanMint/fri.git/%2e%2e/gene.git/info/refs?service=git-upload-pack"),
    ("POST", "/core/forge/jobs/NOTHEX/finish"), ("DELETE", "/core/forge/claim"),
    ("POST", "/core/forge/jobs/aaaaaaaaaaaa/other"),
])
def test_anything_off_the_allowlist_is_refused(w, path, method):
    reply = send(w, method, path, token=mint(), body=None)
    # An authority-form target (`//host/...`) is rejected by the HTTP parser itself, still before any handler.
    assert reply.status_code == 400 if path.startswith("//") else (
        reply.status_code == 403 and reply.json()["error"]["type"] == "not_allowed")
    assert w.upstream.requests == [] and w.core.denied == 0


@pytest.mark.parametrize("tools", [
    [{"type": "web_search_20250305", "name": "web_search"}],
    [{"type": "web_fetch_20250910", "name": "web_fetch"}],
    [{"name": "ok", "input_schema": {"type": "object"}}, {"type": "code_execution_20250522", "name": "x"}],
])
def test_a_server_side_tool_in_the_body_is_refused(w, tools):
    reply = send(w, token=mint(), body={**BODY, "tools": tools})
    assert reply.status_code == 403 and reply.json()["error"]["type"] == "tool_not_allowed"
    assert upstream_calls(w) == []


def test_ordinary_client_tools_pass_and_other_bodies_do_not(w):
    tool = {"name": "read", "description": "d", "input_schema": {"type": "object"}}
    assert send(w, token=mint(), body={**BODY, "tools": [tool]}).status_code == 200
    # Each refusal ends its job's requests, so each one is a job of its own.
    refused = [{**BODY, "mcp_servers": []}, {**BODY, "model": "claude-haiku-5-5"}, {**BODY, "model": "gpt-x"}]
    replies = [send(w, token=mint(f"{n:012x}"), body=body) for n, body in enumerate(refused, 1)]
    assert [r.status_code for r in replies] == [403, 403, 403]
    assert replies[2].json()["error"]["type"] == "model_not_allowed"
    assert send(w, token=mint("0000000000a4"), body={k: v for k, v in BODY.items() if k != "max_tokens"}).status_code == 400
    assert send(w, token=mint("0000000000a5"), body=None, content=b"{not json").status_code == 400
    assert len(upstream_calls(w)) == 1


# --- what is forwarded, and what is settled -------------------------------------------------------------

def test_the_key_is_added_upstream_and_client_auth_is_dropped(w):
    token = mint()
    reply = send(w, token=token, headers={"x-api-key": "client-supplied", "anthropic-version": "2023-06-01",
                                          "Cookie": "a=b"})
    assert reply.status_code == 200
    ((_, _, headers, _),) = upstream_calls(w)
    lowered = {k.lower(): v for k, v in headers.items()}
    assert lowered["x-api-key"] == KEY and "authorization" not in lowered and "cookie" not in lowered
    assert lowered["anthropic-version"] == "2023-06-01"
    assert token not in json.dumps(headers) and w.upstream.violations == []


def test_the_reservation_is_the_worst_case_and_settlement_the_real_cost(w):
    token = mint()
    raw = json.dumps(BODY).encode()
    send(w, token=token, content=raw, headers={"Content-Type": "application/json"}, body=None)
    lines = [json.loads(x) for x in w.ledger_path.read_text().splitlines()]
    reserve, settle = lines
    assert reserve["ev"] == "reserve" and reserve["micros"] == worst_of(raw)
    assert settle["ev"] == "settle" and settle["micros"] == 100 * 2 + 50 * 10


def test_a_streamed_response_is_settled_from_its_usage(w):
    w.upstream.usage = (10, 40)
    reply = send(w, token=mint(), body={**BODY, "stream": True})
    assert reply.status_code == 200 and "message_stop" in reply.text
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 10 * 2 + 40 * 10
    assert w.ledger.totals("aaaaaaaaaaaa").requests == 1


def test_cache_tokens_are_priced_at_their_own_rates(w):
    from fri_forge.proxy import actual_cost
    usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}
    assert actual_cost(w.cfg, "claude-opus-5-5", usage) == 10 * 4 + 5 * 20 + 100 * 0.2 + 20 * 5


def test_a_response_with_no_usage_keeps_the_worst_case(w):
    w.upstream.mode = "nousage"
    streamed = json.dumps({**BODY, "stream": True}).encode()
    plain = json.dumps(BODY).encode()
    for job, raw in (("aaaaaaaaaaaa", streamed), ("bbbbbbbbbbbb", plain)):
        send(w, token=mint(job), content=raw, headers={"Content-Type": "application/json"}, body=None)
        assert w.ledger.totals(job).spent == worst_of(raw)


def test_an_upstream_error_costs_nothing_and_a_hang_keeps_its_reservation(w):
    w.upstream.mode = "error"
    assert send(w, token=mint()).status_code == 529
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 0
    w.upstream.mode = "hang"
    reply = send(w, token=mint("bbbbbbbbbbbb"))
    assert reply.status_code == 502 and reply.json()["error"]["type"] == "upstream"
    # The request may have reached the provider, so its charge is unknown: the hold stays (see round 3).
    assert w.ledger.totals("bbbbbbbbbbbb").spent > 0 and w.ledger._open == {}


def test_count_tokens_needs_a_token_and_costs_nothing(w):
    path = MESSAGES + "/count_tokens"
    count_body = {"model": "claude-sonnet-5-5", "messages": BODY["messages"]}
    assert send(w, path=path, body=count_body).status_code == 401
    assert send(w, path=path, token=mint(), body=count_body).status_code == 200
    assert w.ledger.totals("aaaaaaaaaaaa").spent == 0


def test_a_ledger_that_cannot_be_written_refuses_before_forwarding(w, monkeypatch):
    def broken(fd):
        raise OSError("disk full")
    monkeypatch.setattr(os, "fsync", broken)
    reply = send(w, token=mint())
    assert reply.status_code == 503 and reply.json()["error"]["type"] == "ledger"
    assert upstream_calls(w) == []
    monkeypatch.undo()
    assert send(w, token=mint()).status_code == 503  # still refused: the ledger stays broken until restart
    assert upstream_calls(w) == []


def test_the_ledger_is_fsyncd_on_every_event(w, monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    send(w, token=mint())
    assert len(calls) == 2  # the reservation before forwarding, the settlement after


# --- receipts, canaries, logs ---------------------------------------------------------------------------

def test_the_receipt_is_signed_and_a_tampered_one_does_not_verify(w):
    token = mint()
    send(w, token=token)
    receipt = send(w, "GET", "/receipt", token=token, body=None).json()
    assert set(receipt) == {"job_id", "spent_micros", "requests", "cap_refusals", "at", "sig"}
    assert tokens.verify_receipt(SECRET, receipt) and not tokens.verify_receipt(b"y" * 32, receipt)
    assert not tokens.verify_receipt(SECRET, {**receipt, "spent_micros": 1})
    assert send(w, "GET", "/receipt", body=None).status_code == 401


def test_canaries_never_reach_a_response_a_log_or_the_ledger(w, caplog):
    caplog.set_level(logging.DEBUG)
    token = mint()
    seen = []
    for kwargs in ({"token": token}, {"token": token, "body": {**BODY, "stream": True}}, {"token": "bad"},
                   {"token": mint(ttl=-1)}, {"token": token, "body": {**BODY, "tools": [{"type": "web_search_1"}]}}):
        reply = send(w, **kwargs)
        seen += [reply.text, json.dumps(dict(reply.headers))]
    seen.append(send(w, "GET", "/receipt", token=token, body=None).text)
    seen.append("\n".join(r.getMessage() for r in caplog.records if r.name.startswith("fri_forge")))
    seen.append(w.ledger_path.read_text())
    blob = "\n".join(seen)
    assert KEY not in blob and token not in blob and KEY not in "".join(os.environ.values())
    assert w.upstream.violations == []


def test_logs_name_the_route_and_job_but_no_body_or_header(w, caplog):
    caplog.set_level(logging.INFO, logger="fri_forge.proxy")
    secret_text = "UNIQUE-PROMPT-TEXT"
    send(w, token=mint(), body={**BODY, "messages": [{"role": "user", "content": secret_text}]},
         headers={"anthropic-version": "UNIQUE-HEADER"})
    lines = [r.getMessage() for r in caplog.records if r.name == "fri_forge.proxy"]
    assert lines == ["route=messages job=aaaaaaaaaaaa status=200 cost=700"]
    assert secret_text not in "".join(lines) and "UNIQUE-HEADER" not in "".join(lines)


def test_no_token_appears_in_a_refusal_log_either(w, caplog):
    caplog.set_level(logging.DEBUG, logger="fri_forge.proxy")
    token = mint(ttl=-1)
    send(w, token=token, path="/github/HumanMint/other.git/git-upload-pack")
    send(w, token=token)
    assert token not in "\n".join(r.getMessage() for r in caplog.records)
