"""Round 3 corrections for the dev eval (fri #455): each test is Sol's witness for a finding or has its meaning, plus the
spend invariant (never past the reservation) and the parser table. Fake keys and fake transports only."""
# ruff: noqa: F401, F811  (fixtures imported from test_dev_eval are used by name)

import json
import logging
import os
import re
import signal
from datetime import UTC, datetime

import anthropic
import h11
import httpx2
import pytest
from test_dev_eval import (
    KEY,
    MODEL,
    REPLY,
    REPLY_COST,
    REPLY_TOKENS,
    Wire,
    dev_env,
    dev_run,
    ledger_lines,
    no_ambient_controller,
    seed,
    sse,
)
from test_dev_eval_r2 import fail_writes_after

from fri import fri_eval
from fri.evals import dev as dev_eval


def month_total(env, now=None):
    return dev_eval.month_total(dev_eval.parse_ledger(env.ledger.read_bytes()), now or datetime.now(UTC))


def stopped(env, **kwargs):
    try:
        dev_run(env, **kwargs)
    except SystemExit as exit_:
        return str(exit_)


# --- 1. the ceiling --------------------------------------------------------------------------------------

def test_failed_settles_cannot_repeatedly_lose_the_last_calls_overrun(dev_env, monkeypatch):
    seed(dev_env, total_micros=3)
    fail_writes_after(monkeypatch, 1)
    for _ in range(3):
        stopped(dev_env, max_usd=0.001, month_cap=0.003)
    paid = 3 + len(dev_env.fake.requests) * REPLY_COST
    assert paid <= 3000 + REPLY_COST, (paid, month_total(dev_env))


def test_spend_never_passes_the_reservation_however_the_cap_falls(dev_env):
    stopped(dev_env)  # A first run shows what one request's ceiling is.
    first = dev_env.fake.requests[0]
    ceiling = dev_eval.ceiling(first)
    assert ceiling >= REPLY_COST and ceiling > len(first.content) * 5  # The dearest input rate, cache writes, plus max_tokens.
    for cap in (ceiling - 1, ceiling, 2 * ceiling, 3 * ceiling, 7 * ceiling):
        dev_env.ledger.unlink()
        dev_env.fake.requests.clear()
        seed(dev_env, total_micros=3)  # A cheap history, so the up-front estimate doesn't refuse a small cap first.
        stopped(dev_env, max_usd=cap / 1e6)
        reserve, *rest = ledger_lines(dev_env)[2:]
        spent = rest[0]['total_micros'] if rest else 0
        assert reserve['reserved_micros'] == cap and spent <= cap, (cap, spent)
        if cap < ceiling:
            assert not dev_env.fake.requests  # No call is sent when its ceiling alone doesn't fit.


# --- 2. the UTC month ------------------------------------------------------------------------------------

def test_dispatch_after_midnight_is_accounted_in_its_utc_month(dev_env, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(dev_eval, 'datetime', Clock)
    start = dev_eval.Dev.reserve

    def midnight(dev):
        start(dev)
        Clock.instant = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)

    monkeypatch.setattr(dev_eval.Dev, 'reserve', midnight)
    stopped(dev_env)
    assert month_total(dev_env, Clock.instant) >= len(dev_env.fake.requests) * REPLY_COST
    assert not dev_env.fake.requests and [row['kind'] for row in ledger_lines(dev_env)] == ['reserve']


# --- 3. pending calls ------------------------------------------------------------------------------------

def test_sigterm_after_headers_before_stream_open_keeps_the_reservation(dev_env, monkeypatch):
    async def terminate_after_send(self, **kwargs):
        assert len(dev_env.fake.requests) == 1 and kwargs['response'].status_code == 200
        os.kill(os.getpid(), signal.SIGTERM)
        pytest.fail('dev SIGTERM handler did not run')

    monkeypatch.setattr(anthropic.AsyncAnthropic, '_process_response', terminate_after_send)
    with pytest.raises(SystemExit, match='terminated'):
        dev_run(dev_env)
    assert month_total(dev_env) >= REPLY_COST
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve']


# --- 4. whole SSE events ---------------------------------------------------------------------------------

def multiline(text):
    return re.sub(r'(?m)^(data: .*"type": "message_delta", .*), ("usage": .*)$', r'\1,\ndata: \2', text)


def replying(env, monkeypatch, text_of):
    async def reply(request):
        env.fake.requests.append(request)
        graded = 'verdict' in json.loads(request.content)['output_config']['format']['schema']['properties']
        body, tokens = ({'verdict': 'pass', 'reason': 'fine'}, (60, 9)) if graded else (REPLY, REPLY_TOKENS)
        return httpx2.Response(200, stream=Wire(text_of(sse(body, tokens))), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(env.fake, 'handle_async_request', reply)


def test_sdk_accepted_multiline_usage_is_never_silently_lost(dev_env, monkeypatch):
    replying(dev_env, monkeypatch, multiline)
    stopped(dev_env)
    assert month_total(dev_env) >= len(dev_env.fake.requests) * REPLY_COST


def test_multiline_usage_is_read_whole_and_priced_exactly(dev_env, monkeypatch):
    replying(dev_env, monkeypatch, multiline)
    stopped(dev_env)
    settle = ledger_lines(dev_env)[-1]
    assert settle['kind'] == 'settle' and settle['complete'] and settle['calls'] == len(dev_env.fake.requests)
    assert settle['total_micros'] == 3 * REPLY_COST


def test_final_usage_that_is_not_an_integer_leaves_the_reservation(dev_env, monkeypatch):
    replying(dev_env, monkeypatch, lambda text: text.replace('"output_tokens": 20', '"output_tokens": "20"')
             .replace('"output_tokens": 9', '"output_tokens": "9"'))
    stopped(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve'] and month_total(dev_env) == 5_000_000


# --- 5. the key ------------------------------------------------------------------------------------------

def test_key_replaced_after_preflight_cannot_escape_in_sdk_log(dev_env, monkeypatch, caplog):
    original = dev_eval.start_controller
    fake_key = KEY + '-rotated'

    def replace_key(root):
        replacement = dev_env.tmp / 'replacement'
        replacement.write_text(fake_key + '\nextra')
        replacement.replace(dev_env.tmp / 'fake-key')
        return original(root)

    original_send = dev_env.fake.handle_async_request

    async def serialize(request):  # Raises, as the real HTTP/1 serializer does, if the swapped key reached the request.
        h11.Request(method=request.method, target=request.url.raw_path, headers=request.headers.raw)
        return await original_send(request)  # And the request carries the key that was checked at the start.

    monkeypatch.setattr(dev_eval, 'start_controller', replace_key)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', serialize)
    with caplog.at_level(logging.DEBUG, logger='anthropic._base_client'):
        try:
            dev_run(dev_env)
        except SystemExit as exit_:
            assert fake_key not in str(exit_)
    assert fake_key not in caplog.text


# --- 6. --b ----------------------------------------------------------------------------------------------

def test_release_baseline_short_option_still_parses():
    assert fri_eval.arguments(['--b']).baseline


# The release CLI's options at 94e577614017fd26eac1a030bdb8edbcad3aa37d, as data: (option, dest, a value or None).
BASE_OPTIONS = (('--suite', 'suite', 'sass'), ('--baseline', 'baseline', None), ('--provider', 'provider', 'claude'),
                ('--claude', 'provider', None), ('--claude-model', 'claude_model', 'claude-opus-5-5'),
                ('--record', 'record', 'out.json'), ('--grader-provider', 'grader_provider', 'claude'),
                ('--grader-model', 'grader_model', 'm'), ('--grader-effort', 'grader_effort', 'high'))


@pytest.mark.parametrize('option, dest, value', BASE_OPTIONS)
def test_every_prefix_the_release_parser_took_still_parses_the_same(option, dest, value):
    names = [name for name, _, _ in BASE_OPTIONS]
    companion = ['--provider', 'claude'] if option == '--claude-model' else []  # The base needs it too.
    expect = getattr(fri_eval.arguments([option, *([value] if value else []), *companion]), dest)
    for end in range(3, len(option)):  # `--` and at least one letter.
        prefix = option[:end]
        if names.count(prefix) or sum(name.startswith(prefix) for name in names) != 1:
            continue  # Exact names parse as themselves, and an ambiguous prefix was an error on the base.
        assert getattr(fri_eval.arguments([prefix, *([value] if value else []), *companion]), dest) == expect, prefix


# --- 7. directory fsync ----------------------------------------------------------------------------------

def test_first_paid_call_waits_for_new_ledger_directory_entry(dev_env, monkeypatch):
    real_fsync = os.fsync
    sent_with_durable_name = []
    synced = False
    original = dev_env.fake.handle_async_request
    assert not dev_env.ledger.exists()

    def fsync(fd):
        nonlocal synced
        real_fsync(fd)
        if os.path.samestat(os.fstat(fd), dev_env.ledger.parent.stat()):
            synced = True

    async def reply(request):
        sent_with_durable_name.append(synced)
        return await original(request)

    monkeypatch.setattr(dev_eval.os, 'fsync', fsync)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reply)
    dev_run(dev_env)
    assert sent_with_durable_name and all(sent_with_durable_name)


def test_a_directory_the_run_created_is_synced_with_its_parent(dev_env, monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(dev_eval.os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_ino), real_fsync(fd))[1])
    nested = dev_env.tmp / 'made' / 'deeper' / 'ledger.jsonl'
    dev_eval.open_ledger(nested)[0].close()
    for directory in (dev_env.tmp, dev_env.tmp / 'made', dev_env.tmp / 'made' / 'deeper'):
        assert directory.stat().st_ino in synced, directory


# --- 8. the torn line ------------------------------------------------------------------------------------

def test_a_torn_ledger_line_is_named_and_the_earlier_lines_are_said_to_be_intact(dev_env):
    seed(dev_env, settled=False, total_micros=3)
    dev_env.ledger.write_text(dev_env.ledger.read_text() + '{"at": "2026-12-0')
    message = stopped(dev_env)
    assert 'line 2' in message and 'earlier lines are intact' in message
    assert len(ledger_lines_raw(dev_env)) == 2  # Nothing was truncated or rewritten.


def ledger_lines_raw(env):
    return env.ledger.read_text().splitlines()
