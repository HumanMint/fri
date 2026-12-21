"""Replies on either provider through fri_provider: failover both ways, offline with fakes for both transports."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import httpx
import pytest

from fri import fri_chat, fri_provider
from fri.fri_chat import (
    CUT_OFF,
    FIZZLED,
    IMAGE_LINK,
    RATE_LIMITED,
    REFUSED,
    UNREADABLE,
    Chat,
)
from fri.fri_provider import Failover, call, cost_micros, route
from fri.fri_responses import REACTIONS
from fri.state.store import CLAUDE_MODELS
from fri.subscription import SubscriptionError

IMAGE = 'data:image/png;base64,iVBORw0KGgo='
REPLY = {'response_kind': 'reply', 'allow_closing': False, 'reaction': None, 'reply': 'eh, works',
         'request_draft': None, 'notes': []}
OPUS = 'claude-opus-5-6'


def context(**extra):
    return {'model': 'gpt-6.1-sol', 'effort': 'medium', 'facts': [], 'source': {'channel_id': '1'},
            'turns': [{'input': 'yo', 'reply': 'sup', 'source': {'kind': 'legacy_unverified'}}], **extra}


def sse(*events):
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events)


def completed(reply=REPLY):
    return sse({'type': 'response.completed', 'response': {'status': 'completed', 'usage': {'input_tokens': 3}, 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(reply)}]}]}})


def chat(*responses, calls=None, token=lambda: 'fictional-token'):
    """A Chat whose plan answers with these, in order: a status code, (status, body), or an exception to raise."""
    queue = list(responses) or [429]

    def handle(request):
        (calls if calls is not None else []).append(json.loads(request.content))
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (answer, '')
        return httpx.Response(status, text=body)
    return Chat(SimpleNamespace(access_token=token), httpx.MockTransport(handle))


class MidStream(Exception):
    """Raised from get_final_message, after the stream opened."""


class FakeClaude:
    """Stands in for anthropic.AsyncAnthropic: records the stream request and returns a scripted message."""
    requests, keys, options = [], [], []
    outcome = None

    def __init__(self, api_key, **options):
        FakeClaude.keys.append(api_key)
        FakeClaude.options.append(options)
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, **request):
        FakeClaude.requests.append(request)
        outcome = FakeClaude.outcome.pop(0) if isinstance(FakeClaude.outcome, list) else FakeClaude.outcome

        class Stream:
            async def __aenter__(self):
                if isinstance(outcome, Exception) and not isinstance(outcome, MidStream):
                    raise outcome
                return self

            async def __aexit__(self, *exc):
                return False

            async def __aiter__(self):
                if isinstance(outcome, MidStream):
                    raise anthropic.APIConnectionError(request=httpx.Request('POST', 'https://api.example'))
                yield SimpleNamespace(type='message_stop')

            async def get_final_message(self):
                return outcome
        return Stream()


def message(text=json.dumps(REPLY), stop_reason='end_turn', model=OPUS):
    return SimpleNamespace(model=model, stop_reason=stop_reason, content=[SimpleNamespace(type='text', text=text)],
                           usage=SimpleNamespace(input_tokens=10, output_tokens=7, cache_read_input_tokens=100,
                                                 cache_creation_input_tokens=5), model_dump=lambda: {})


def status_error(cls, status, text='nope', body=None):
    response = httpx.Response(status, request=httpx.Request('POST', 'https://api.example'))
    return cls(text, response=response, body=body)


def bad_request(text):
    return status_error(anthropic.BadRequestError, 400, text)


@pytest.fixture
def claude(monkeypatch, tmp_path):
    key = tmp_path / 'anthropic-key'
    key.write_text('fictional-key\n')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
    monkeypatch.setattr(anthropic, 'AsyncAnthropic', FakeClaude)
    FakeClaude.requests, FakeClaude.keys, FakeClaude.options, FakeClaude.outcome = [], [], [], message()
    return key


def test_429_with_key_answers_through_claude_laid_out_for_the_cache(claude):
    calls = []
    result = asyncio.run(chat(calls=calls).respond('look at this', context(images=[IMAGE])))
    assert len(calls) == 1 and FakeClaude.keys == ['fictional-key'] and FakeClaude.options[0]['max_retries'] == 0
    assert (result.status, result.reply, result.response_kind, result.error) == ('completed', 'eh, works', 'reply', '')
    assert (result.model, result.effort, result.provider) == (OPUS, 'medium', 'claude')
    assert result.counters == {'input_tokens': 115, 'output_tokens': 7, 'cached_input_tokens': 100,
                               'reasoning_output_tokens': None}
    assert result.cost_micros == cost_micros(OPUS, 10, 7, 100, 5) == 10*4 + 7*20 + 20 + 25
    request, sent = FakeClaude.requests[0], calls[0]
    # Breakpoint 1: INSTRUCTIONS alone, byte for byte; the turn's variable rules after it, uncached.
    first, second = request['system']
    assert first == {'type': 'text', 'text': fri_chat.INSTRUCTIONS, 'cache_control': {'type': 'ephemeral'}}
    assert 'cache_control' not in second
    assert first['text'] + second['text'] == (
        sent['instructions'] + '\nWhen the chat already contains a clear, supported answer, confirm it in a few words '
        'and credit who answered. Skip the recap and jab.\n'
        'Explain reactions from the post and the recorded counts without guessing who reacted '
        'or why. For a take on an earlier post, name its specific subject before the opinion. '
        'React to a meme using its supplied setup and the details you actually see. '
        'If the speaker is confused by your last answer, explain the missing point plainly. '
        'Start a requested checklist or other deliverable in the requested format, without preamble.\n'
        'A plain greeting or goodnight can stand alone. Don\'t assume the speaker\'s local day or time. '
        'When response_options '
        'allows it, use an allowed reaction or quiet for a simple "gotcha gotcha" after a completed exchange. '
        'If only the timezone is missing for a time conversion, ask which timezone the poster meant '
        'in one short question. Wait for the answer before giving a converted time.\n'
        'For an unexplained run of characters or emoji, describe what appears on screen without '
        'speculating about a hidden message. If asked what another member likes, answer from visible '
        'evidence or say you don\'t know. Keep whose notes you have out of that answer. '
        'When the speaker corrects a remembered fact, use only '
        'what they confirm. If the correction stands alone, acknowledge it in one short line and '
        'stop there. Say a saved note changed only when a '
        'receipt confirms it. Offer memory settings only if asked. A withdrawn request tells you the text was '
        'removed after a privacy change. It tells you nothing about the owner\'s earlier decision.'
    )
    assert 'cache_control' not in request  # No automatic breakpoint after the changing last message.
    assert request['model'] == OPUS and request['output_config']['effort'] == 'medium'
    assert request['fallbacks'] == 'default' and request['betas'] == ['server-side-fallback-2026-07-01']
    assert 'thinking' not in request and 'temperature' not in request
    schema = request['output_config']['format']['schema']
    assert 'maxLength' not in json.dumps(schema) and 'action' not in schema['properties']
    assert 'tools' not in request and 'tool_choice' not in request  # Nothing offered: a one-call turn, no tools at all.
    assert schema['properties']['reaction'] == {'anyOf': [{'type': 'null'}, {'type': 'string', 'enum': list(REACTIONS)}]}
    user, assistant, last = request['messages']
    assert user == {'role': 'user', 'content': sent['input'][0]['content']}
    # Breakpoint 2: the last saved turn's assistant message.
    assert assistant == {'role': 'assistant', 'content': [{'type': 'text', 'text': 'sup',
                                                           'cache_control': {'type': 'ephemeral'}}]}
    assert last['content'][0] == {'type': 'text', 'text': sent['input'][-1]['content'][0]['text']}
    assert last['content'][1:] == [
        {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'iVBORw0KGgo='}}]
    assert not any('cache_control' in json.dumps(block) for block in last['content'])


def test_without_history_only_the_system_breakpoint_is_set(claude):
    asyncio.run(chat().respond('hi', context(turns=[])))
    request = FakeClaude.requests[0]
    assert [m['role'] for m in request['messages']] == ['user']
    assert json.dumps(request).count('cache_control') == 1


@pytest.mark.parametrize('effort', ['high', 'xhigh'])
def test_opus_reply_sends_and_reports_the_requested_effort(claude, effort):
    actual = chat()
    actual.force_provider = 'claude'
    result = asyncio.run(actual.respond('hi', context(claude_chat_model=OPUS, effort=effort)))
    assert result.effort == FakeClaude.requests[0]['output_config']['effort'] == effort


def test_an_image_by_url_refuses_without_any_claude_request(claude):
    result = asyncio.run(chat().respond('look', context(images=[IMAGE, 'https://cdn.example/a.webp'])))
    assert (result.status, result.error, FakeClaude.requests) == ('failed', IMAGE_LINK, [])


def test_link_card_rule_reaches_claude_in_its_reordered_place(claude):
    calls = []
    asyncio.run(chat(calls=calls).respond('this?', context(message_link_cards=[{'title': 'x'}])))
    assert ''.join(block['text'] for block in FakeClaude.requests[0]['system']).startswith(calls[0]['instructions'])
    assert calls[0]['instructions'].startswith(fri_chat.INSTRUCTIONS + fri_chat.CARDS_RULE)


@pytest.mark.parametrize('content', [None, '', '  \n'])
def test_without_a_usable_key_a_429_fails_as_before(claude, content):
    if content is None:
        claude.unlink()
    else:
        claude.write_text(content)
    result = asyncio.run(chat().respond('hi', context()))
    assert (result.status, result.error, result.model, result.counters) == ('failed', RATE_LIMITED, None, {})
    assert FakeClaude.requests == []


# plan -> Claude: each failover class, then exactly one Claude request.
@pytest.mark.parametrize('answer,reason', [
    (429, 'rate_limited'), (500, 'overloaded'), (503, 'overloaded'),
    (httpx.ConnectError('refused'), 'connection'), (httpx.ConnectTimeout('slow'), 'connection'),
    ((200, sse({'type': 'response.created', 'response': {}}, {'type': 'response.failed', 'response': {
        'status': 'failed', 'output': [], 'error': {'code': 'subscription_sharing_usage_limit_exceeded'}}})),
     'usage_limit')])
def test_plan_failovers_try_claude_once(claude, answer, reason):
    calls, seen = [], []
    result = asyncio.run(chat(answer, calls=calls).respond('hi', context(fence={'record': lambda *a: seen.append(a)})))
    assert (result.status, result.reply, result.model) == ('completed', 'eh, works', OPUS)
    assert len(calls) == 1 and len(FakeClaude.requests) == 1
    assert [(a[0], a[4]) for a in seen] == [('chatgpt', reason), ('claude', None)]


def test_a_refused_sign_in_fails_over_after_the_full_checks(claude):
    def refused():
        raise SubscriptionError('reconnect me')
    order = []

    async def ready():
        order.append('ready')
    seen = []
    result = asyncio.run(chat(token=refused).respond('hi', context(fence={
        'record': lambda *a: seen.append(a)}), ready=ready))
    assert result.status == 'completed' and len(FakeClaude.requests) == 1
    assert order == ['ready']  # The full checks once, right before the only request.
    assert [(a[0], a[3].error, a[4]) for a in seen] == [('chatgpt', 'reconnect me', 'auth'), ('claude', '', None)]


@pytest.mark.parametrize('answer', [400, 401, 403, 404,
                                    (200, sse({'type': 'response.failed', 'response': {'status': 'failed', 'output': [
                                        {'type': 'message'}], 'error': {'code': 'usage_limit_reached'}}})),
                                    (200, sse({'type': 'response.failed', 'response': {'status': 'failed',
                                                                                       'error': {'code': 'server_error'}}})),
                                    (200, completed({'nope': 1}))])
def test_other_plan_failures_never_fall_back(claude, answer):
    result = asyncio.run(chat(answer).respond('hi', context()))
    assert result.status != 'completed' and result.error != RATE_LIMITED and FakeClaude.requests == []


def test_an_unreadable_plan_reply_says_why_without_its_content(claude, caplog):
    caplog.set_level(logging.INFO, 'fri.fri_chat')
    result = asyncio.run(chat((200, completed({**REPLY, 'reply': 'secret words', 'notes': 'x'}))).respond('hi', context()))
    assert (result.status, result.error, result.detail) == ('invalid_output', UNREADABLE, 'Invalid notes')
    assert 'secret words' not in caplog.text and 'Invalid notes' in caplog.text


def test_a_plan_stream_cut_off_after_it_answered_does_not_fall_back(claude):
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type": "response.output_text.delta", "delta": "x"}\n\n'
            raise httpx.ReadError('gone')
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Broken()))
    result = asyncio.run(Chat(SimpleNamespace(access_token=lambda: 't'), transport).respond('hi', context()))
    assert result.error == CUT_OFF and FakeClaude.requests == []


# Claude -> plan, with Claude primary.
@pytest.mark.parametrize('error,reason', [
    (status_error(anthropic.RateLimitError, 429), 'rate_limited'),
    (status_error(anthropic.InternalServerError, 529, 'overloaded'), 'overloaded'),
    (status_error(anthropic.InternalServerError, 500), 'overloaded'),
    (anthropic.APIConnectionError(request=httpx.Request('POST', 'https://api.example')), 'connection'),
    (TimeoutError(), 'connection'),
    (status_error(anthropic.BadRequestError, 400, 'Your credit balance is too low to access the API'), 'billing'),
    (status_error(anthropic.APIStatusError, 402), 'billing'),
    (status_error(anthropic.AuthenticationError, 401), 'auth'),
    (status_error(anthropic.PermissionDeniedError, 403), 'auth')])
def test_claude_failovers_try_the_plan_once(claude, error, reason):
    FakeClaude.outcome, calls, seen = error, [], []
    subject = chat((200, completed()), calls=calls)
    result = asyncio.run(subject.respond('hi', context(provider='claude', fence={
        'record': lambda *a: seen.append(a)})))
    assert (result.status, result.reply, result.provider) == ('completed', 'eh, works', 'chatgpt')
    assert len(FakeClaude.requests) == 1 and len(calls) == 1
    assert [(a[0], a[1], a[4]) for a in seen] == [('claude', OPUS, reason), ('chatgpt', 'gpt-6.1-sol', None)]
    assert bool(subject.latched()) == (reason in ('billing', 'auth'))


@pytest.mark.parametrize('broken', ['key', 'sdk'])
def test_no_claude_key_or_sdk_goes_to_the_plan_without_a_claude_request(claude, monkeypatch, broken):
    if broken == 'key':
        claude.unlink()
    else:
        monkeypatch.delitem(__import__('sys').modules, 'anthropic')
        monkeypatch.setattr(fri_chat.importlib, 'import_module', lambda name: (_ for _ in ()).throw(ImportError(name)))
    calls, seen = [], []
    result = asyncio.run(chat((200, completed()), calls=calls).respond('hi', context(provider='claude', fence={
        'record': lambda *a: seen.append(a)})))
    assert result.status == 'completed' and len(calls) == 1 and FakeClaude.requests == []
    assert [a[0] for a in seen] == ['chatgpt']  # Nothing went to Claude, so there's nothing of it to record.


@pytest.mark.parametrize('outcome,error', [
    (message(stop_reason='max_tokens'), FIZZLED), (MidStream(), FIZZLED),
    (bad_request('messages: invalid image'), FIZZLED), (json.JSONDecodeError('bad', '', 0), FIZZLED),
    (IndexError(), FIZZLED), (OSError('read error'), FIZZLED)])
def test_other_claude_failures_never_fall_back(claude, outcome, error):
    FakeClaude.outcome, calls = outcome, []
    result = asyncio.run(chat((200, completed()), calls=calls).respond('hi', context(provider='claude')))
    assert (result.status, result.error, result.model, calls) == ('failed', error, OPUS, [])


def test_unreadable_claude_output_is_judged_like_the_plans(claude):
    FakeClaude.outcome = message(text='not json')
    result = asyncio.run(chat((200, completed())).respond('hi', context(provider='claude')))
    assert (result.status, result.error, result.detail) == ('invalid_output', UNREADABLE, 'JSONDecodeError')


def test_a_refusal_declines_in_voice_and_is_recorded_as_one(claude):
    FakeClaude.outcome, calls, seen = message(stop_reason='refusal'), [], []
    result = asyncio.run(chat((200, completed()), calls=calls).respond('hi', context(provider='claude', fence={
        'record': lambda *a: seen.append(a)})))
    assert (result.status, result.error, result.failover) == ('failed', REFUSED, 'refusal')
    assert REFUSED != RATE_LIMITED and calls == [] and len(seen) == 1


def claude_text(request):
    return json.dumps(request['messages'])


@pytest.mark.parametrize('primary', ['chatgpt', 'claude'])
def test_the_full_checks_run_again_before_the_second_provider_and_its_request_is_rebuilt(claude, primary):
    """fri #424 round 1, B1: the second provider's request goes out only after the turn's full checks run again, and is
    built from the context they leave: a turn they drop never reaches it."""
    FakeClaude.outcome = status_error(anthropic.InternalServerError, 503) if primary == 'claude' else message()
    calls, seen, runs = [], [], []
    turns = [{'input': 'synthetic withdrawn words', 'reply': 'sup', 'source': {'kind': 'legacy_unverified'}}]
    subject = chat(503 if primary == 'chatgpt' else (200, completed()), calls=calls)

    async def ready():
        runs.append(True)
        if len(runs) == 2:  # Taken back while the first provider failed.
            turns.clear()
    result = asyncio.run(subject.respond('hi', context(provider=primary, turns=turns, fence={
        'record': lambda *a: seen.append(a)}), ready=ready))
    assert result.status == 'completed' and len(runs) == 2
    first, second = (calls[0], FakeClaude.requests[0]) if primary == 'chatgpt' else (FakeClaude.requests[0], calls[0])
    assert 'synthetic withdrawn words' in json.dumps(first)
    assert 'synthetic withdrawn words' not in json.dumps(second)
    assert [a[4] for a in seen] == ['overloaded', None]


@pytest.mark.parametrize('primary', ['chatgpt', 'claude'])
def test_a_refusal_in_the_checks_before_the_second_provider_sends_nothing(claude, primary):
    FakeClaude.outcome = status_error(anthropic.RateLimitError, 429)
    calls, seen, runs = [], [], []

    async def ready():
        runs.append(True)
        if len(runs) == 2:
            raise PermissionError('taken back')
    subject = chat(429, calls=calls)
    with pytest.raises(PermissionError):
        asyncio.run(subject.respond('hi', context(provider=primary, fence={
            'record': lambda *a: seen.append(a)}), ready=ready))
    assert (len(calls), len(FakeClaude.requests)) == ((1, 0) if primary == 'chatgpt' else (0, 1))
    assert [a[0] for a in seen] == [primary]  # The first attempt's usage is still kept.


def test_spend_guard_reported_during_preparation_blocks_the_claude_fallback(claude):
    calls, checks = [], []
    turn = context(provider='chatgpt')

    async def ready():
        checks.append(True)
        if len(checks) == 2:
            turn['claude_spend_guard'] = True

    result = asyncio.run(chat(429, calls=calls).respond('hi', turn, ready=ready))
    assert result.error == RATE_LIMITED and len(calls) == 1 and not FakeClaude.requests


def test_the_billing_latch_skips_claude_for_fifteen_minutes(claude, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(fri_chat.time, 'monotonic', lambda: clock[0])
    FakeClaude.outcome = status_error(anthropic.APIStatusError, 402)
    subject = chat((200, completed()))
    asyncio.run(subject.respond('hi', context(provider='claude')))
    assert subject.latched()['reason'] == 'billing' and len(FakeClaude.requests) == 1
    FakeClaude.outcome = message()
    clock[0] += fri_chat.CLAUDE_LATCH - 1
    assert asyncio.run(subject.respond('hi', context(provider='claude'))).provider == 'chatgpt'
    assert len(FakeClaude.requests) == 1  # Skipped: no doomed round trip.
    clock[0] += 2
    assert subject.latched() is None
    assert asyncio.run(subject.respond('hi', context(provider='claude'))).provider == 'claude'


def test_the_plans_cache_hint_comes_back_after_an_hour(claude, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(fri_chat.time, 'monotonic', lambda: clock[0])
    calls = []
    subject = chat(400, calls=calls)
    for step in (0, fri_chat.CACHE_RETRY - 1, 2):
        clock[0] += step
        asyncio.run(subject.respond('hi', context()))
    assert ['prompt_cache_key' in call for call in calls] == [True, False, True]


def test_force_provider_answers_on_that_provider_alone(claude):
    calls = []
    subject = chat(200, calls=calls)
    subject.force_provider, subject.claude_chat_model = 'claude', 'claude-sonnet-5-5'
    result = asyncio.run(subject.respond('hi', context()))
    assert calls == [] and result.status == 'completed' and result.provider == 'claude'
    assert FakeClaude.requests[0]['model'] == 'claude-sonnet-5-5' and result.elapsed_ms >= 0
    FakeClaude.outcome = status_error(anthropic.RateLimitError, 429)
    assert asyncio.run(subject.respond('hi', context())).error == RATE_LIMITED and calls == []  # No failover.


def test_route_follows_the_controller_and_the_tier_map():
    assert route({}, 'gpt-6.1-sol', 'high') == [('chatgpt', 'gpt-6.1-sol', 'high'), ('claude', OPUS, 'high')]
    assert route({'provider': 'claude'}, 'gpt-6-luna', 'low') == [('claude', 'claude-haiku-5-5', 'low'),
                                                                  ('chatgpt', 'gpt-6-luna', 'low')]
    assert route({'provider': 'claude', 'claude_chat_model': 'claude-sonnet-5-5'}, 'gpt-6.2-sol', 'high')[0] == (
        'claude', 'claude-sonnet-5-5', 'high')
    assert route({'provider': 'claude'}, 'gpt-unknown', 'high')[0] == ('claude', OPUS, 'high')


@pytest.mark.parametrize('tier,model', [('gpt-6.2-sol', 'claude-opus-5-6'), ('gpt-6.1-sol', 'claude-opus-5-6'),
                                        ('gpt-6.1-terra', 'claude-sonnet-5-6'), ('gpt-6-luna', 'claude-haiku-5-5')])
def test_each_tier_names_its_default_claude_model_in_the_request(claude, tier, model):
    assert route({'provider': 'claude', 'claude_chat_model': ''}, tier, 'high')[0] == ('claude', model, 'high')
    asyncio.run(chat().respond('hi', context(provider='claude', model=tier)))
    assert FakeClaude.requests[0]['model'] == model


@pytest.mark.parametrize('model', ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5'])
def test_a_stored_claude_model_is_the_one_asked(claude, model):
    for tier in fri_provider.TIERS:
        assert route({'provider': 'claude', 'claude_chat_model': model}, tier, 'high')[0] == ('claude', model, 'high')
    asyncio.run(chat().respond('hi', context(provider='claude', claude_chat_model=model)))
    assert FakeClaude.requests[0]['model'] == model


def test_call_tries_the_second_provider_once_and_only_after_a_failover():
    tried = []

    async def attempt(provider, model, effort):
        tried.append(provider)
        if provider == 'a':
            raise Failover('overloaded', 'first')
        raise Failover('rate_limited', 'second')
    result, attempts = asyncio.run(call([('a', 'm', 'e'), ('b', 'm', 'e'), ('c', 'm', 'e')], attempt))
    assert tried == ['a', 'b'] and result == 'second'
    assert [(a[0], a[4]) for a in attempts] == [('a', 'overloaded'), ('b', 'rate_limited')]

    async def answers(provider, model, effort):
        return provider
    assert asyncio.run(call([('a', 'm', 'e'), ('b', 'm', 'e')], answers))[0] == 'a'


def test_cost_counts_cache_reads_and_writes_at_their_own_price():
    assert cost_micros('claude-haiku-5-5', 1000, 100, 1000, 0) == round(1000*0.1 + 100*0.5 + 1000*0.01)
    assert cost_micros('gpt-6.1-sol', 1, 1) is None
    assert cost_micros(OPUS, 10**9, 10**9) == fri_provider.MAX_COST_MICROS
    assert {*CLAUDE_MODELS, *fri_provider.TIERS.values()} <= set(fri_provider.PRICES)


@pytest.mark.parametrize('new,old', [('claude-opus-5-6', 'claude-opus-5-5'), ('claude-sonnet-5-6', 'claude-sonnet-5-5')])
def test_the_new_models_cost_what_the_ones_before_them_do(new, old):
    used = {'fresh': 1000, 'output': 200, 'read': 3000, 'written': 400, 'searches': 1}
    assert type(cost_micros(new, **used)) is int and cost_micros(new, **used) == cost_micros(old, **used) > 0





def claude_sse(text, last_event, **usage):
    """Synthetic Messages stream up to the given final event."""
    events = [('message_start', {'type': 'message_start', 'message': {
                  'id': 'msg_synthetic', 'type': 'message', 'role': 'assistant', 'model': OPUS, 'content': [],
                  'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 3, 'output_tokens': 1, **usage}}}),
              ('content_block_start', {'type': 'content_block_start', 'index': 0,
                                       'content_block': {'type': 'text', 'text': ''}}),
              ('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                       'delta': {'type': 'text_delta', 'text': text}}),
              ('content_block_stop', {'type': 'content_block_stop', 'index': 0})]
    if last_event in ('message_delta', 'message_stop'):
        events += [('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn', 'stop_sequence': None},
                                      'usage': {'output_tokens': 9}})]
    if last_event == 'message_stop':
        events.append(('message_stop', {'type': 'message_stop'}))
    return ''.join(f'event: {name}\ndata: {json.dumps(data)}\n\n' for name, data in events)


@pytest.mark.parametrize('last_event', ['content_block_stop', 'message_delta', 'message_stop'])
def test_a_claude_stream_without_its_last_events_is_not_an_answer(monkeypatch, tmp_path, last_event):
    """fri #424 round 1: a valid reply in a stream cut before message_delta/message_stop is a failed reply, with no
    action. The real SDK parses synthetic SSE from a mock transport; nothing leaves the process."""
    key = tmp_path / 'anthropic-key'
    key.write_text('fictional-key\n')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
    output = json.dumps(REPLY)
    httpx2 = pytest.importorskip('httpx2')  # The SDK's own HTTP client.
    transport = httpx2.MockTransport(lambda request: httpx2.Response(
        200, headers={'content-type': 'text/event-stream'}, text=claude_sse(output, last_event)))
    client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient', lambda **options: client(transport=transport, **options))
    result = asyncio.run(chat().respond('hi', context(provider='claude')))
    if last_event == 'message_stop':
        assert result.status == 'completed' and result.reply == REPLY['reply']
    else:
        assert (result.status, result.error, result.action, result.provider) == ('failed', CUT_OFF, None, 'claude')


@pytest.mark.parametrize('stop_reason', ['model_context_window_exceeded', 'pause_turn', 'compaction',
                                         'stop_sequence', 'max_tokens', 'schema_enforcement_failed'])
def test_a_reply_requires_claude_to_finish_its_turn(claude, stop_reason):
    FakeClaude.outcome = message(stop_reason=stop_reason)
    result = asyncio.run(chat().respond('hi', context(provider='claude')))
    assert (result.status, result.action, result.provider) == ('failed', None, 'claude')
    assert result.cost_micros


def tool_stream(name, arguments, call_id='call_1', *, final_output=False):
    """The plan's stream for one tool call: the call's item, its arguments in two deltas, then a bare terminal event."""
    half = len(arguments) // 2
    item = {'type': 'function_call', 'call_id': call_id, 'name': name}
    return sse({'type': 'response.output_item.added', 'output_index': 0, 'item': {**item, 'arguments': ''}},
               {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'delta': arguments[:half]},
               {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'delta': arguments[half:]},
               {'type': 'response.function_call_arguments.done', 'output_index': 0, 'arguments': arguments},
               {'type': 'response.completed', 'response': {'status': 'completed', 'usage': {}, 'output': [
                   {**item, 'arguments': arguments}] if final_output else []}})


def tool_use(name='read_recent', **args):
    return SimpleNamespace(type='tool_use', id='toolu_1', name=name, input=args or {'channel_id': '5', 'window': 'pins'})


def claude_message(*blocks, stop_reason='tool_use'):
    done = message(stop_reason=stop_reason)
    done.content = list(blocks)
    return done


PINS = {'channel_id': '5', 'window': 'pins'}
OFFER = {'read_recent': {'channels': []}}


def test_a_reply_that_failed_its_schema_is_never_read(claude, monkeypatch):
    """Valid reply JSON and an available tool call beside the stop reason change nothing: a failed attempt, not retried."""
    parse_reply, parse_tool_call = Mock(), Mock()
    monkeypatch.setattr(fri_chat, 'parse_reply', parse_reply)
    monkeypatch.setattr(fri_chat, 'parse_tool_call', parse_tool_call)
    FakeClaude.outcome, calls = message(stop_reason='schema_enforcement_failed'), []
    FakeClaude.outcome.content.append(tool_use())
    result = asyncio.run(chat((200, completed()), calls=calls).respond('hi', context(provider='claude', actions=OFFER)))
    assert (result.status, result.error, result.action, result.reply) == ('failed', FIZZLED, None, '')
    assert not parse_reply.called and not parse_tool_call.called
    assert len(FakeClaude.requests) == 1 and calls == []


def step(images=(), **extra):
    """The context of the turn's second request: what the runner builds after read_recent ran."""
    trace = [{'call_id': 'toolu_1', 'name': 'read_recent', 'args': PINS, 'receipt': {'kind': 'read_recent', 'messages': []},
              'remaining_actions': {}, 'new_images': list(images)}]
    return context(actions={}, initial_tools=('read_recent',), initial_actions=OFFER, tool_trace=trace, **extra)


def test_a_one_call_turn_sends_no_tools_on_either_provider(claude):
    calls = []
    asyncio.run(chat((200, completed()), calls=calls).respond('hi', context(provider='chatgpt')))
    asyncio.run(chat().respond('hi', context(provider='claude')))
    sent, request = calls[0], FakeClaude.requests[0]
    assert not {'tools', 'tool_choice', 'parallel_tool_calls'} & set(sent) and not {'tools', 'tool_choice'} & set(request)
    assert 'action' not in sent['text']['format']['schema']['properties']
    assert len(calls) == len(FakeClaude.requests) == 1


def test_claude_calls_a_tool_then_gets_its_result_with_the_same_prefix(claude):
    FakeClaude.outcome = [claude_message(tool_use()), message()]
    first = asyncio.run(chat().respond('whats pinned', context(provider='claude', actions=OFFER)))
    assert (first.status, first.reply, first.tool_call_id) == ('completed', '', 'toolu_1')
    assert first.action == {'kind': 'read_recent', **PINS}
    asked = FakeClaude.requests[0]
    assert [tool['name'] for tool in asked['tools']] == ['read_recent'] and 'strict' not in json.dumps(asked['tools'])
    assert asked['tool_choice'] == {'type': 'auto', 'disable_parallel_tool_use': True}
    assert 'action' not in asked['output_config']['format']['schema']['properties']
    last = asyncio.run(chat().respond('whats pinned', {**step(images=[IMAGE]), 'provider': 'claude', 'images': [IMAGE]}))
    assert last.status == 'completed' and last.reply == 'eh, works' and not last.action
    again = FakeClaude.requests[1]
    # The tools stay (the cache's bytes), barred from use; the call and its result follow the first request's messages.
    assert again['tools'] == asked['tools'] and again['tool_choice'] == {'type': 'none'}
    assert again['messages'][:len(asked['messages'])] == asked['messages']
    called, result = again['messages'][-2:]
    assert called == {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'read_recent', 'input': PINS}]}
    text, image = result['content'][0]['content']
    assert result['content'][0]['tool_use_id'] == 'toolu_1' and image['type'] == 'image'
    assert json.loads(text['text']) == {'receipt': {'kind': 'read_recent', 'messages': []}, 'available_actions': {}}


@pytest.mark.parametrize('blocks,stop', [([tool_use(), tool_use()], 'tool_use'), ([tool_use()], 'end_turn'),
                                         ([tool_use(name='web_refine', query='x')], 'tool_use'),
                                         ([tool_use(channel_id='5', window='pins', extra=1)], 'tool_use')])
def test_claude_tool_calls_are_one_available_valid_call_that_stops_the_turn(claude, blocks, stop):
    FakeClaude.outcome = claude_message(*blocks, stop_reason=stop)
    result = asyncio.run(chat().respond('hi', context(provider='claude', actions=OFFER)))
    assert (result.status, result.action) == ('invalid_output', None)


def test_a_failover_keeps_the_turns_tool_calls_and_checks_again_first(claude):
    calls, runs = [], []

    async def ready():
        runs.append(True)
    asked = {**step(images=[IMAGE]), 'provider': 'chatgpt', 'images': [IMAGE]}
    result = asyncio.run(chat(503, calls=calls).respond('whats pinned', asked, ready=ready))
    sent, request = calls[0], FakeClaude.requests[0]
    assert result.provider == 'claude' and len(runs) == 2
    assert [item.get('type') for item in sent['input'][-3:]] == ['function_call', 'function_call_output', None]
    assert sent['input'][-1]['content'][1]['type'] == 'input_image' and 'parallel_tool_calls' in sent
    assert request['messages'][-1]['content'][0]['type'] == 'tool_result'


@pytest.mark.parametrize('final_output', [False, True])
def test_the_plan_streams_a_tool_call_and_takes_it_from_either_place(claude, final_output):
    calls = []
    answer = (200, tool_stream('read_recent', json.dumps(PINS), final_output=final_output))
    result = asyncio.run(chat(answer, calls=calls).respond('whats pinned', context(provider='chatgpt', actions=OFFER)))
    assert (result.status, result.reply, result.tool_call_id) == ('completed', '', 'call_1')
    assert result.action == {'kind': 'read_recent', **PINS}
    tool = calls[0]['tools'][0]
    assert (tool['name'], tool['strict']) == ('read_recent', True) and calls[0]['tool_choice'] == 'auto'
    assert calls[0]['parallel_tool_calls'] is False and 'action' not in calls[0]['text']['format']['schema']['properties']


def test_the_plan_gets_a_tools_result_and_may_not_call_two(claude):
    calls = []
    asyncio.run(chat((200, completed()), calls=calls).respond('whats pinned', {**step(), 'provider': 'chatgpt'}))
    sent = calls[0]
    assert sent['tool_choice'] == 'none' and [tool['name'] for tool in sent['tools']] == ['read_recent']
    assert [item['type'] for item in sent['input'][-2:]] == ['function_call', 'function_call_output']
    assert json.loads(sent['input'][-1]['output'])['receipt'] == {'kind': 'read_recent', 'messages': []}
    two = sse({'type': 'response.completed', 'response': {'status': 'completed', 'usage': {}, 'output': [
        {'type': 'function_call', 'call_id': name, 'name': 'read_recent', 'arguments': json.dumps(PINS)}
        for name in ('a', 'b')]}})
    result = asyncio.run(chat((200, two)).respond('hi', context(provider='chatgpt', actions=OFFER)))
    assert (result.status, result.action) == ('invalid_output', None)


def test_a_rejected_tool_call_names_a_fixed_reason_never_the_output(claude, caplog):
    """fri #424 round 1, B2: a play URL whose port the URL parser quotes in its own error stays out of detail and logs."""
    caplog.set_level(logging.INFO, 'fri.fri_chat')
    arguments = json.dumps({'action': 'play', 'argument': 'https://youtube.com:synthetic-private-port-text'})
    result = asyncio.run(chat((200, tool_stream('gene_command', arguments))).respond(
        'play it', context(provider='chatgpt', actions={'gene_command': {}})))
    assert (result.status, result.detail) == ('invalid_output', 'Invalid or unavailable action')
    assert 'synthetic-private-port-text' not in caplog.text
