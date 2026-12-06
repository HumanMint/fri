"""Round-4 review witnesses (fri #455), each failing on fd67013."""
# ruff: noqa: F401, F811  (fixtures imported from test_dev_eval are used by name)

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx2
import pytest
from test_dev_eval import (
    REPLY_COST,
    dev_env,
    dev_run,
    ledger_lines,
    no_ambient_controller,
)

from fri.evals import dev as dev_eval


def test_sdk_proxy_transport_does_not_bypass_the_meter(dev_env, monkeypatch):
    # The SDK uses its own HTTP transport class for environment proxy mounts.
    from anthropic import _base_client

    proxy = SimpleNamespace(calls=0)

    class OfflineProxy(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            pass

        async def handle_async_request(self, request):
            proxy.calls += 1
            return await dev_env.fake.handle_async_request(request)

    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.invalid:3128')
    monkeypatch.setattr(_base_client, 'AsyncHTTPTransport', OfflineProxy)
    try:
        dev_run(dev_env)
    except SystemExit:
        pass  # An explicit rejection before forwarding is safe too.
    rows = ledger_lines(dev_env)
    counted = rows[-1].get('total_micros', rows[0]['reserved_micros']) if rows else 0
    assert counted >= proxy.calls * REPLY_COST, (counted, proxy.calls)


class Clock(datetime):
    before = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    after = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    instant = before

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


def test_ceiling_calculation_crossing_midnight_cannot_dispatch_in_old_month(dev_env, monkeypatch):
    monkeypatch.setattr(Clock, 'instant', Clock.before)
    monkeypatch.setattr(dev_eval, 'datetime', Clock)
    ceiling = dev_eval.ceiling

    def calculate(request):
        limit = ceiling(request)
        Clock.instant = Clock.after
        return limit

    monkeypatch.setattr(dev_eval, 'ceiling', calculate)
    try:
        dev_run(dev_env)
    except SystemExit:
        pass
    rows = dev_eval.parse_ledger(dev_env.ledger.read_bytes())
    assert dev_eval.month_total(rows, Clock.after) >= len(dev_env.fake.requests) * REPLY_COST


def test_refund_requires_reservation_month_to_still_be_current(dev_env, monkeypatch):
    monkeypatch.setattr(Clock, 'instant', Clock.before)
    monkeypatch.setattr(dev_eval, 'datetime', Clock)
    finish = dev_eval.Dev.finish

    def after_midnight(dev):
        assert dev.dispatched == dev.resolved == 3
        Clock.instant = Clock.after
        finish(dev)

    monkeypatch.setattr(dev_eval.Dev, 'finish', after_midnight)
    dev_run(dev_env)
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve']


def test_cr_terminated_cumulative_usage_counts_like_sdk_usage(dev_env, monkeypatch):
    import re

    from test_dev_eval import REPLY, REPLY_TOKENS, Wire, sse

    text = sse(REPLY, REPLY_TOKENS)
    delta = re.search(r'event: message_delta\ndata: [^\n]+\n\n', text).group()
    interim = delta.replace('"output_tokens": 20', '"output_tokens": 2').replace('"end_turn"', 'null')
    text = text.replace(delta, interim + delta.replace('\n', '\r') + '\n')

    async def reply(request):
        dev_env.fake.requests.append(request)
        return httpx2.Response(
            200, stream=Wire(text), headers={'content-type': 'text/event-stream'},
        )

    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reply)
    try:
        dev_run(dev_env)
    except SystemExit:
        pass  # Refusal to settle a response the meter cannot decode is also safe.
    rows = ledger_lines(dev_env)
    counted = rows[-1].get('total_micros', rows[0]['reserved_micros'])
    assert counted >= sum(report['cost_micros'] for report in dev_env.reports)


def test_unusable_cache_usage_cannot_refund_the_reservation(dev_env, monkeypatch):
    from test_dev_eval_r3 import replying

    replying(dev_env, monkeypatch, lambda text: text.replace(
        '"output_tokens": 20}', '"output_tokens": 20, "cache_creation_input_tokens": "90"}',
    ))
    try:
        dev_run(dev_env)
    except SystemExit:
        pass
    assert [row['kind'] for row in ledger_lines(dev_env)] == ['reserve']


def test_pinned_key_remains_available_when_file_is_removed(dev_env, monkeypatch):
    start_controller = dev_eval.start_controller

    def start(root):
        (dev_env.tmp / 'fake-key').unlink()
        return start_controller(root)

    monkeypatch.setattr(dev_eval, 'start_controller', start)
    dev_run(dev_env)
    assert len(dev_env.fake.requests) == 3


@pytest.mark.parametrize('name', ['HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'])
def test_dev_refuses_any_proxy_the_client_libraries_would_mount(dev_env, monkeypatch, name):
    monkeypatch.setenv(name, 'http://proxy.invalid:3128')
    with pytest.raises(SystemExit, match='proxy'):
        dev_run(dev_env)
    assert not dev_env.fake.requests
