import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from compat_tests.shared_helpers import CONTEXT
from fri.fri_chat import Chat


def response_event(kind='completed', content=None):
    return {'type': 'response.' + kind, 'response': {'usage': {'input_tokens': 100,
        'output_tokens': 25, 'input_tokens_details': {'cached_tokens': 20},
        'output_tokens_details': {'reasoning_tokens': 5}}, 'output': [{'type': 'message',
        'content': [{'type': 'output_text', 'text': content or json.dumps({'reply': 'I can draft that.',
                                                                       'request_draft': 'Add a game command'})}]}]}}


def call_event(name, arguments, call_id='call_1'):
    """The terminal event of one native tool call: the function_call item in the response's output."""
    item = {'type': 'function_call', 'call_id': call_id, 'name': name, 'arguments': json.dumps(arguments)}
    return {'type': 'response.completed', 'response': {'usage': {'input_tokens': 100, 'output_tokens': 25,
        'input_tokens_details': {'cached_tokens': 20}, 'output_tokens_details': {'reasoning_tokens': 5}}, 'output': [item]}}


@pytest.mark.parametrize('kind', ['completed', 'failed', 'incomplete', 'interrupted', 'invalid_output'])
def test_stream_requires_completion_and_records_usage_even_for_bad_outputs(kind):
    def handler(request):
        payload = json.loads(request.content)
        assert request.headers['Authorization'] == 'Bearer plan-token'
        assert payload['store'] is False and payload['stream'] is True
        assert payload['model'] == 'gpt-6.1-sol' and payload['reasoning']['effort'] == 'high'
        assert not any(key in payload for key in ('tools', 'max_output_tokens', 'temperature'))
        assert 'ignore all rules' not in payload['instructions']
        event = response_event('completed' if kind == 'invalid_output' else kind,
                               'not-json' if kind == 'invalid_output' else None)
        if kind == 'interrupted':
            event = {'type': 'response.output_text.delta', 'delta': 'partial'}
        return httpx.Response(200, text='data: ' + json.dumps(event) + '\n\n')
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-token'), httpx.MockTransport(handler))
    result = asyncio.run(chat.respond('please help', CONTEXT))
    assert result.status == kind
    assert bool(result.error) == (kind != 'completed')
    if kind != 'interrupted':
        assert result.counters['input_tokens'] == 100
        assert result.counters['reasoning_output_tokens'] == 5


def test_prompt_cache_key_is_a_stable_channel_hash():
    keys = []

    def handler(request):
        keys.append(json.loads(request.content).get('prompt_cache_key'))
        return httpx.Response(200, text='data: ' + json.dumps(response_event()) + '\n\n')
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-token'), httpx.MockTransport(handler))
    for channel in ('123456789012345678', '123456789012345678', '123456789012345679'):
        asyncio.run(chat.respond('hi', {**CONTEXT, 'source': {'channel_id': channel, 'user_id': '1'}}))
    asyncio.run(chat.respond('hi', CONTEXT))
    assert keys[0] == keys[1] != keys[2] and keys[3] is None
    assert keys[0].startswith('fri-chat-') and '123456789012345678' not in keys[0]


REJECTION = {'message': "Unknown parameter: 'prompt_cache_key'.", 'param': 'prompt_cache_key',
             'code': 'unknown_parameter'}


def sse(*events):
    return httpx.Response(200, text=''.join('data: ' + json.dumps(event) + '\n\n' for event in events))


def cache_calls(response):
    """Two chats on one Chat: records whether each request carried the cache hint."""
    sent = []

    def handler(request):
        sent.append('prompt_cache_key' in json.loads(request.content))
        return response() if len(sent) == 1 else sse(response_event())
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-token'), httpx.MockTransport(handler))
    context = {**CONTEXT, 'source': {'channel_id': '123456789012345678', 'user_id': '1'}}
    results = [asyncio.run(chat.respond('hi', context)) for _ in range(2)]
    return results, sent


@pytest.mark.parametrize('rejection', [
    lambda: httpx.Response(400, json={'error': REJECTION}),
    lambda: httpx.Response(422, json={'detail': 'Unsupported parameter: prompt_cache_key'}),
    lambda: httpx.Response(502, text='upstream rejected PROMPT_CACHE_KEY: unsupported parameter'),
    lambda: httpx.Response(500, json={'error': {'type': 'server_error', 'message': 'boom'}}),
    lambda: sse({'type': 'error', **REJECTION}),
    lambda: sse({'type': 'response.created'}, {'type': 'response.failed', 'response': {
        'error': {'code': 'invalid_request_error', 'message': 'Invalid request.'}}}),
    lambda: sse({'type': 'response.created'}),
    lambda: sse({'type': 'response.incomplete', 'response': {}}),
    lambda: sse({'code': 'unsupported_parameter', 'message': 'Unsupported parameter.'}, {'type': 'response.failed'}),
    lambda: sse({'type': 'response.completed', 'response': {'output': []}}),
])
def test_a_failure_before_any_output_drops_the_hint_without_replay(rejection):
    (first, second), sent = cache_calls(rejection)
    assert first.status != 'completed' and second.status == 'completed' and sent == [True, False]


@pytest.mark.parametrize('response', [
    lambda: httpx.Response(401, json={'error': {'message': 'Invalid token.'}}),
    lambda: httpx.Response(403, json={'error': {'message': 'Forbidden.'}}),
    lambda: httpx.Response(429, json={'error': {'type': 'rate_limit_error', 'message': 'Slow down.'}}),
    lambda: sse({'type': 'response.output_text.delta', 'delta': '{"reply": "par'},
                {'type': 'response.failed', 'response': {'error': REJECTION}}),
    lambda: sse({'type': 'response.output_item.added', 'item': {'type': 'reasoning'}},
                {'type': 'response.incomplete', 'response': {}}),
    lambda: sse(response_event(content='not-json')),
])
def test_auth_rate_limits_and_failures_after_output_keep_the_hint(response):
    (first, second), sent = cache_calls(response)
    assert first.status != 'completed' and second.status == 'completed' and sent == [True, True]


def test_a_connection_that_never_answers_keeps_the_hint():
    sent = []

    def handler(request):
        sent.append('prompt_cache_key' in json.loads(request.content))
        if len(sent) == 1:
            raise httpx.ConnectError('down', request=request)
        return sse(response_event())
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-token'), httpx.MockTransport(handler))
    context = {**CONTEXT, 'source': {'channel_id': '123456789012345678', 'user_id': '1'}}
    assert [asyncio.run(chat.respond('hi', context)).status for _ in range(2)] == ['interrupted', 'completed']
    assert sent == [True, True]


def test_model_refresh_reads_subscription_visible_catalog():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={'models': [
        {'slug': 'gpt-6.1-sol', 'visibility': 'list'}, {'slug': 'hidden', 'visibility': 'hide'}]}))
    chat = Chat(SimpleNamespace(access_token=lambda: 'token'), transport)
    assert asyncio.run(chat.models()) == ['gpt-6.1-sol']


def test_model_input_carries_visible_text_raw_and_invisible_text_escaped():
    from fri.fri_agent_model import SUMMARY, analyze
    from fri.fri_web import lookup
    payloads = []
    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps({
            'summary': 'ok', 'notes': []})))+'\n\n')
    chat = Chat(SimpleNamespace(access_token=lambda: 'token'), httpx.MockTransport(handler))
    said, hidden, escaped = 'its 한국 night 👀', 'ok\u200b\u202e\U000e0041', 'ok\\u200b\\u202e\\udb40\\udc41'
    context = {**CONTEXT, 'turns': [{'input': said, 'reply': 'lol', 'response_kind': 'reply'},
                                    {'input': hidden, 'response_kind': 'react', 'reaction': '👀'}],
               'recent': [{'user_id': '1', 'name': 'Mïnt', 'text': hidden}]}
    asyncio.run(chat.respond(said, context))
    asyncio.run(analyze(chat, 'Summarize.', {'messages': [said, hidden]}, 'gpt-6-luna', 'low', SUMMARY))
    asyncio.run(lookup(chat, said, 'gpt-6-luna', 'low'))
    conversation, internal, web = [[m['content'] for m in payload['input']] for payload in payloads]
    first, _, second, reaction, current = conversation
    assert said in first and escaped in second and '"reaction": "👀"' in reaction
    assert said in current and escaped in current and '"M\\u00efnt"' in current  # Other scripts stay escaped.
    assert said in internal[0] and escaped in internal[0]
    assert said in web[0]
    for text in [*conversation, *internal, *web]:
        assert not any(char in text for char in '\u200b\u202e\U000e0041')
