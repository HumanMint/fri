import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from fri import fri_agent_model, fri_web
from fri.fri_agent_model import STRING, analyze, obj
from fri.fri_chat import Chat


def plan_output(value):
    event = {'type': 'response.completed', 'response': {'output': [{
        'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(value)}]}]}}
    return httpx.Response(200, text='data: ' + json.dumps(event) + '\n\n')


def chat_for(transport):
    chat = Chat(SimpleNamespace(), httpx.MockTransport(transport))
    chat.headers = AsyncMock(return_value={})
    return chat


def response(*blocks, stop='end_turn'):
    return SimpleNamespace(content=blocks, model='claude-haiku-5-5', stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=100, output_tokens=10, cache_read_input_tokens=0,
                                                 cache_creation_input_tokens=0,
                                                 server_tool_use=SimpleNamespace(web_search_requests=1)))


def mock_claude(monkeypatch, module, *responses):
    sent = []

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_final_message(self):
            return responses[len(sent) - 1]

    class Client:
        def __init__(self, **options):
            self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, **request):
            sent.append(request)
            return Stream()

    sdk = SimpleNamespace(AsyncAnthropic=Client, APIError=RuntimeError, DefaultAsyncHttpxClient=lambda **options: None)
    monkeypatch.setattr(module, 'claude_sdk', AsyncMock(return_value=(sdk, 'synthetic')))
    return sent


def test_background_claude_uses_the_role_tier_and_validates_output(monkeypatch):
    sent = mock_claude(monkeypatch, fri_agent_model,
                       response(SimpleNamespace(type='text', text='{"answer":"ok"}')))
    chat = chat_for(lambda request: httpx.Response(500))
    schema = obj({'answer': STRING})
    result, counters, status = asyncio.run(analyze(chat, 'Check.', {'case': 'synthetic'}, 'gpt-6-luna', 'low',
                                                   schema, provider_config={'provider': 'claude'}))
    assert (result, status, counters['output_tokens']) == ({'answer': 'ok'}, 'completed', 10)
    request, = sent
    assert request['model'] == 'claude-haiku-5-5'
    assert request['output_config'] == {'effort': 'low', 'format': {'type': 'json_schema', 'schema': schema}}
    assert 'tools' not in request


def test_background_failover_rechecks_before_sending_and_grader_never_uses_claude(monkeypatch):
    sent = mock_claude(monkeypatch, fri_agent_model)
    plan_calls = []

    def plan(request):
        plan_calls.append(request)
        return httpx.Response(503) if len(plan_calls) == 1 else plan_output({'answer': 'ok'})

    chat = chat_for(plan)
    ready = AsyncMock(side_effect=[True, False])
    schema = obj({'answer': STRING})
    args = (chat, 'Check.', {}, 'gpt-6-luna', 'low', schema)
    _, _, status = asyncio.run(analyze(*args, ready=ready, provider_config={'provider': 'chatgpt'}))
    assert status == 'erased' and not sent
    assert [call.args[0] for call in ready.await_args_list] == ['chatgpt', 'claude']
    chat.force_provider = 'claude'
    value, _, status = asyncio.run(analyze(*args, provider='chatgpt'))
    assert (value, status) == ({'answer': 'ok'}, 'completed') and not sent


def test_web_continues_public_only_tool_calls_with_same_budget_and_fresh_gate(monkeypatch):
    search = SimpleNamespace(type='web_search_tool_result', content=['verified'])
    text = SimpleNamespace(type='text', text='Public answer.',
                           citations=[SimpleNamespace(url='https://example.org/source'),
                                      SimpleNamespace(url='http://127.0.0.1/private')])
    sent = mock_claude(monkeypatch, fri_web, response(search, stop='pause_turn'), response(text))
    chat = chat_for(lambda request: httpx.Response(500))
    ready = AsyncMock(return_value=True)
    result, _, status = asyncio.run(fri_web.lookup(chat, 'What happened?', 'gpt-6-luna', 'low', ready=ready,
                                                   provider_config={'provider': 'claude'}))
    assert status == 'completed' and result['sources'] == ['https://example.org/source']
    first, second = sent
    assert first['tools'] == second['tools'] and sum(tool['max_uses'] for tool in first['tools']) == 5
    assert set(json.loads(first['messages'][0]['content'])) == {'utc_date', 'question'}
    assert second['messages'][1] == {'role': 'assistant', 'content': (search,)}
    assert ready.await_count == 2
