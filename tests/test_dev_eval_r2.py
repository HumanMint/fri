"""Round 2 corrections for the dev eval (fri #455): each test is a reviewer's witness or has its meaning, and the
reservation row's invariant. Fake keys and fake transports only; the real network is denied by the dev_env fixture."""
# ruff: noqa: F401, F811  (fixtures imported from test_dev_eval are used by name)

import asyncio
import errno
import gzip
import json
import os
from datetime import UTC, datetime

import anthropic
import h11
import httpx2
import pytest
from test_dev_eval import (  # noqa: F401
    KEY,
    REPLY,
    REPLY_COST,
    REPLY_TOKENS,
    STATUS,
    Wire,
    dev_env,
    dev_run,
    ledger_lines,
    no_ambient_controller,
    plan_reply,
    release_run,
    seed,
    sse,
    unit_ceiling,
)

from fri import fri_eval
from fri.evals import dev as dev_eval


def month_total(env):
    return dev_eval.month_total(dev_eval.parse_ledger(env.ledger.read_bytes()), datetime.now(UTC))


class FailingWrites:
    """The ledger handle with its first `after` writes fine and every later one failing, as a full disk does."""

    def __init__(self, handle, after):
        self.handle, self.after = handle, after

    def __getattr__(self, name):
        return getattr(self.handle, name)

    def write(self, data):
        if self.after <= 0:
            raise OSError(errno.ENOSPC, 'synthetic failure')
        self.after -= 1
        return self.handle.write(data)


def fail_writes_after(monkeypatch, after):
    real = dev_eval.open_ledger

    def opened(path):
        handle, data = real(path)
        return FailingWrites(handle, after), data
    monkeypatch.setattr(dev_eval, 'open_ledger', opened)


# --- 1. the reservation row -----------------------------------------------------------------------------

def test_a_reservation_of_the_runs_cap_is_durable_before_the_first_paid_call(dev_env, monkeypatch):
    seen, real = [], dev_env.fake.handle_async_request

    async def peek(request):
        seen.append(ledger_lines(dev_env))
        return await real(request)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', peek)
    dev_run(dev_env)
    assert [(row['kind'], row.get('reserved_micros')) for row in seen[0]] == [('reserve', 5_000_000)]
    reserve, settle = ledger_lines(dev_env)
    assert (reserve['kind'], settle['kind'], settle['run_id']) == ('reserve', 'settle', reserve['run_id'])
    assert settle['total_micros'] == 3 * REPLY_COST and month_total(dev_env) == 3 * REPLY_COST


def test_a_failed_reservation_write_sends_nothing(dev_env, monkeypatch):
    fail_writes_after(monkeypatch, 0)
    with pytest.raises(SystemExit):
        dev_run(dev_env)
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_a_failed_settling_write_leaves_the_reservation_counted(dev_env, monkeypatch):
    fail_writes_after(monkeypatch, 1)
    dev_run(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve'] and month_total(dev_env) == 5_000_000


def test_an_unpriced_response_leaves_the_reservation_counted(dev_env, monkeypatch):
    async def silent(request):
        dev_env.fake.requests.append(request)
        return httpx2.Response(200, stream=Wire(''), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', silent)
    with pytest.raises(SystemExit, match='usage'):
        dev_run(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve'] and month_total(dev_env) == 5_000_000


def test_a_call_that_dies_in_flight_leaves_the_reservation_counted(dev_env, monkeypatch):
    async def dies(request):
        dev_env.fake.requests.append(request)
        raise httpx2.ReadError('connection lost after the request was sent')
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', dies)
    with pytest.raises(SystemExit):
        dev_run(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve'] and len(dev_env.fake.requests) == 1


def test_a_run_that_never_settles_costs_its_cap_of_headroom(dev_env, monkeypatch):
    monkeypatch.setattr(dev_eval.Dev, 'finish', lambda self: None)  # What SIGKILL leaves: the reservation only.
    dev_run(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve'] and month_total(dev_env) == 5_000_000
    dev_env.fake.requests.clear()
    with pytest.raises(SystemExit, match='monthly cap'):
        dev_run(dev_env, month_cap=5)
    assert not dev_env.fake.requests


def test_two_runs_in_sequence_settle_separately(dev_env):
    dev_run(dev_env)
    dev_run(dev_env)
    kinds = [row['kind'] for row in ledger_lines(dev_env)]
    assert kinds == ['reserve', 'settle', 'reserve', 'settle'] and month_total(dev_env) == 6 * REPLY_COST
    assert len({row['run_id'] for row in ledger_lines(dev_env)}) == 2


def test_the_month_total_counts_settled_runs_at_cost_and_unsettled_ones_at_their_cap(dev_env):
    seed(dev_env, total_micros=700)
    seed(dev_env, settled=False, reserved_micros=2_000)
    seed(dev_env, at='2020-01-15T00:00:00+00:00', settled=False, reserved_micros=9_000)  # Another month.
    assert month_total(dev_env) == 2_700


def test_a_settling_row_without_its_reservation_refuses(dev_env):
    seed(dev_env, total_micros=5)
    lines = dev_env.ledger.read_text().splitlines()
    dev_env.ledger.write_text(lines[1] + '\n')
    with pytest.raises(SystemExit):
        dev_run(dev_env)
    assert not dev_env.fake.requests


def test_the_estimate_uses_only_settled_complete_runs(dev_env):
    seed(dev_env, total_micros=3_000)
    seed(dev_env, settled=False, reserved_micros=90_000)
    assert dev_eval.estimate('pronouns', 3, dev_eval.parse_ledger(dev_env.ledger.read_bytes())) == 3_000


# --- B1 -------------------------------------------------------------------------------------------------

def test_a_compressed_response_is_never_requested_and_never_goes_unmetered(dev_env, monkeypatch, unit_ceiling):
    class GzipWire(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield gzip.compress(sse(REPLY, REPLY_TOKENS).encode())

    async def reply(request):
        dev_env.fake.requests.append(request)
        return httpx2.Response(200, stream=GzipWire(), headers={
            'content-type': 'text/event-stream', 'content-encoding': 'gzip'})

    seed(dev_env, total_micros=3)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reply)
    for _ in range(3):
        try:
            dev_run(dev_env, month_cap=0.001)
        except SystemExit:
            pass
    assert dev_env.fake.requests and all(r.headers['accept-encoding'] == 'identity' for r in dev_env.fake.requests)
    assert len(dev_env.fake.requests) * REPLY_COST + 3 <= 1000 + REPLY_COST  # No second run spends the same headroom.
    assert month_total(dev_env) >= 1000 - 3  # The unreadable run's reservation counts, not zero.


# --- B2 -------------------------------------------------------------------------------------------------

def test_an_offset_timestamp_counts_in_the_utc_month(dev_env, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 1, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(dev_eval, 'datetime', Clock)
    seed(dev_env, suite='sass', at='2026-11-30T18:00:00-08:00', total_micros=49_999_000)  # 02:00 UTC on 12-01: December.
    seed(dev_env, at='2026-12-01T11:00:00+00:00', total_micros=3)
    seed(dev_env, at='2026-11-30T23:00:00+00:00', total_micros=777)  # November.
    assert dev_eval.month_total(dev_eval.parse_ledger(dev_env.ledger.read_bytes()), Clock.now(UTC)) == 49_999_003
    with pytest.raises(SystemExit, match='cap'):  # The month has 997 left: not even one call's ceiling.
        dev_run(dev_env)
    assert not dev_env.fake.requests
    assert [row['reserved_micros'] for row in ledger_lines(dev_env) if row['kind'] == 'reserve'][-1] == 997


# --- B3 -------------------------------------------------------------------------------------------------

def test_an_orderly_append_failure_does_not_restore_allowance(dev_env, monkeypatch):
    seed(dev_env, total_micros=3, cases=3)  # A cheap history, so the up-front estimate lets a small cap start.
    fail_writes_after(monkeypatch, 1)  # The reservation is written; every settling write fails.
    for _ in range(3):
        try:
            dev_run(dev_env, max_usd=0.5, month_cap=1)
        except (OSError, SystemExit):
            pass
    assert [row['kind'] for row in ledger_lines(dev_env)].count('settle') == 1  # Only the seed's own.
    assert len(dev_env.fake.requests) == 6  # Two runs spent; the third found the month's allowance still counted.
    assert 6 * REPLY_COST // 3 + 3 <= month_total(dev_env) <= 1_000_000


# --- B4 -------------------------------------------------------------------------------------------------

def test_a_key_with_an_embedded_newline_never_reaches_the_sdk_log(dev_env, monkeypatch, caplog):
    (dev_env.tmp / 'fake-key').write_text(KEY + '\nextra')

    async def reject_at_http_serialization(request):
        h11.Request(method=request.method, target=request.url.raw_path, headers=request.headers.raw)
        raise AssertionError('expected invalid header')

    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reject_at_http_serialization)
    with caplog.at_level('DEBUG', logger='anthropic._base_client'):
        try:
            dev_run(dev_env)
        except SystemExit as stopped:
            assert KEY not in str(stopped)
    assert KEY not in caplog.text and not dev_env.fake.requests and not ledger_lines(dev_env)


@pytest.mark.parametrize('key', [KEY + ' tail', KEY + '\tx', KEY + '\x00', KEY + '\r\nx'])
def test_a_key_with_whitespace_or_a_control_character_is_refused_by_a_fixed_message(dev_env, key):
    (dev_env.tmp / 'fake-key').write_text(key)
    with pytest.raises(SystemExit) as stopped:
        dev_run(dev_env)
    assert KEY not in str(stopped.value) and not dev_env.fake.requests and not ledger_lines(dev_env)


# --- B5 -------------------------------------------------------------------------------------------------

def test_the_release_path_still_raises_on_an_interrupted_claude_grader(tmp_path, monkeypatch, capsys):
    key = tmp_path / 'fake-key'
    key.write_text('fixture-only-claude-key')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))

    class Cut(httpx2.AsyncByteStream):
        async def __aiter__(self):
            start = {'type': 'message_start', 'message': {
                'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5',
                'content': [], 'stop_reason': None, 'stop_sequence': None,
                'usage': {'input_tokens': 60, 'output_tokens': 1}}}
            yield ('event: message_start\ndata: ' + json.dumps(start) + '\n\n').encode()
            raise httpx2.ReadError('fixture interrupted')

    hits = []

    def provider(request):
        hits.append(request)
        return httpx2.Response(200, stream=Cut(), headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient', lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(provider), **kwargs))
    main = fri_eval.main

    async def with_claude_grader(*args, **kwargs):
        return await main(*args, **kwargs, grader={'provider': 'claude'})

    monkeypatch.setattr(fri_eval, 'main', with_claude_grader)
    with pytest.raises(httpx2.ReadError, match='fixture interrupted'):
        release_run(tmp_path, monkeypatch, capsys, 'sass')
    assert len(hits) == 1


# --- S1, S2 ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize('limit', [{'month_cap': 1e308}, {'max_usd': 1e308}])
def test_a_limit_too_large_to_convert_refuses_cleanly(dev_env, limit):
    with pytest.raises(SystemExit):
        dev_run(dev_env, **limit)
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_a_run_with_an_auth_failure_after_a_billed_call_is_incomplete(dev_env, monkeypatch):
    real = dev_env.fake.handle_async_request

    async def reply(request):
        if dev_env.fake.requests:
            dev_env.fake.status = 401
        return await real(request)

    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reply)
    dev_run(dev_env)
    row = ledger_lines(dev_env)[-1]
    assert row['kind'] == 'settle' and row['complete'] is False and row['total_micros'] == REPLY_COST
