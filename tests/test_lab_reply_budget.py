"""The gateway reply uses the development ledger with one SDK and wire attempt."""

import asyncio
import json
from types import SimpleNamespace

import anthropic
import pytest
from test_claude_fallback import context
from test_dev_eval import KEY, REPLY, REPLY_COST, REPLY_TOKENS, Wire, sse

from fri import fri_agent_model, fri_chat, fri_web
from fri.evals import lab_reply
from fri.evals.lab_reply import bind_lab_reply


@pytest.fixture
def lab(tmp_path, monkeypatch):
    key = tmp_path / 'dev-key'
    key.write_text(KEY)
    ledger = tmp_path / 'ledger'
    calls, requests = [], []
    result = SimpleNamespace(status=200, broken=False)
    sdk = anthropic.AsyncAnthropic

    def construct(**kwargs):
        calls.append(kwargs['max_retries'])
        return sdk(**kwargs)

    async def on_request(request):
        requests.append(request)
        if result.status != 200:
            return lab_reply.httpx2.Response(result.status, json={
                'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'grammar is too large'}})
        text = sse(REPLY, REPLY_TOKENS)
        if result.broken:
            marker = text.index('event: message_stop')
            text = text[:marker]
        return lab_reply.httpx2.Response(200, stream=Wire(text), headers={'content-type': 'text/event-stream'})

    def forbid():
        pytest.fail('the Lab used a subscription or the default Claude key')

    monkeypatch.delenv('ANTHROPIC_CUSTOM_HEADERS', raising=False)
    monkeypatch.setattr(fri_chat, 'claude_key', forbid)
    monkeypatch.setattr(anthropic, 'AsyncAnthropic', construct)
    monkeypatch.setattr(lab_reply.httpx2, 'AsyncHTTPTransport',
                        lambda **kwargs: lab_reply.httpx2.MockTransport(on_request))
    chat = fri_chat.Chat(SimpleNamespace(access_token=forbid))
    return SimpleNamespace(chat=chat, key=key, ledger=ledger, calls=calls, requests=requests, result=result)


def ask(lab):
    return asyncio.run(lab.chat.respond('hi fri', context()))


def rows(lab):
    return [json.loads(line) for line in lab.ledger.read_text().splitlines()]


def test_one_reply_and_durable_receipt(lab):
    with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key) as budget:
        assert [(row['kind'], row['reserved_micros']) for row in rows(lab)] == [('reserve', 5_000_000)]
        assert ask(lab).reply == REPLY['reply']
        assert ask(lab).status == 'failed'
        assert budget.receipt is None
    assert ask(lab).status == 'failed'
    assert lab.calls == [0]
    request, = lab.requests
    body = json.loads(request.content)
    assert 'fallbacks' not in body
    assert 'server-side-fallback' not in request.headers.get('anthropic-beta', '')
    assert 'tools' not in body
    assert [row['kind'] for row in rows(lab)] == ['reserve', 'settle']
    assert budget.receipt.run_id == rows(lab)[-1]['run_id']
    assert budget.receipt.cost_micros == budget.receipt.month_total_micros == rows(lab)[-1]['total_micros'] == REPLY_COST


@pytest.mark.parametrize('amount', [0, 0.01])
def test_without_budget_sdk_is_never_constructed(lab, amount):
    if amount:
        with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key, max_usd=amount):
            assert ask(lab).status == 'failed'
    else:
        with pytest.raises(ValueError, match='cap'):
            with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key, max_usd=amount):
                pytest.fail('invalid budget was admitted')
        assert ask(lab).status == 'failed'
        assert not lab.ledger.exists()
    assert lab.calls == lab.requests == []


def test_no_flat_retry_or_ancillary_sdk_access(lab):
    lab.result.status = 400

    async def ancillary():
        assert await fri_agent_model.analyze(lab.chat, 'unused', {}, 'm', 'medium', {}) == ({}, {}, 'failed')
        assert (await fri_web.lookup(lab.chat, 'unused', 'm', 'medium'))[-1] == 'failed'

    with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key) as budget:
        asyncio.run(ancillary())
        assert lab.calls == lab.requests == []
        assert ask(lab).status == 'failed'
        assert ask(lab).status == 'failed'
    assert budget.receipt is None
    assert lab.calls == [0]
    assert len(lab.requests) == 1


def test_unpriced_stream_keeps_reservation(lab):
    lab.result.broken = True
    with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key) as budget:
        assert ask(lab).status == 'failed'
    assert budget.receipt is None
    assert [row['kind'] for row in rows(lab)] == ['reserve']


def test_failed_reservation_never_opens_the_sdk(lab, monkeypatch):
    def refuse(dev, row):
        raise OSError('synthetic ledger write failure')

    monkeypatch.setattr(lab_reply.Dev, 'write', refuse)
    with pytest.raises(SystemExit, match='nothing was sent'):
        with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key):
            pytest.fail('a failed reservation was admitted')
    assert ask(lab).status == 'failed'
    assert lab.calls == lab.requests == []


def test_concurrent_reply_cannot_claim_the_same_reservation(lab):
    async def both():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def ready():
            waiting.set()
            await release.wait()

        task = asyncio.create_task(lab.chat.respond('hi fri', context(), ready=ready))
        await waiting.wait()
        try:
            assert (await lab.chat.respond('again', context())).status == 'failed'
            assert lab.calls == lab.requests == []
        finally:
            release.set()
        assert (await task).reply == REPLY['reply']

    with bind_lab_reply(lab.chat, ledger=lab.ledger, key_file=lab.key):
        asyncio.run(both())
    assert lab.calls == [0]
    assert len(lab.requests) == 1
