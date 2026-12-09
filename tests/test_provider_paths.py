import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from fri import fri_agent_model, fri_continuity_eval, fri_web
from fri.fri_agent_model import STRING, analyze, obj
from fri.fri_chat import Chat, ChatResult
from fri.fri_errors import AuthorErased, GateClosed, TurnUnreachable
from fri.fri_provider import Failover


def plan_output(value):
    event = {'type': 'response.completed', 'response': {'output': [{
        'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(value)}]}]}}
    return httpx.Response(200, text='data: ' + json.dumps(event) + '\n\n')


def chat_for(transport):
    chat = Chat(SimpleNamespace(), httpx.MockTransport(transport))
    chat.headers = AsyncMock(return_value={})
    return chat


def response(*blocks, stop='end_turn', model='claude-haiku-5-5'):
    return SimpleNamespace(content=blocks, model=model, stop_reason=stop,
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

        async def __aiter__(self):
            if not getattr(responses[len(sent)-1], 'truncated', False):
                yield SimpleNamespace(type='message_stop')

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


def test_truncated_structured_stream_never_returns_its_valid_json(monkeypatch):
    partial = response(SimpleNamespace(type='text', text='{"answer":"ok"}'))
    partial.truncated = True
    mock_claude(monkeypatch, fri_agent_model, partial)
    chat = chat_for(lambda request: httpx.Response(500))
    result, counters, status = asyncio.run(analyze(chat, 'Check.', {}, 'gpt-6-luna', 'low', obj({'answer': STRING}),
                                                   provider_config={'provider': 'claude'}))
    assert (result, status, counters['output_tokens']) == ({}, 'incomplete', 10)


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


def test_background_requests_encode_only_what_each_providers_gate_keeps(monkeypatch):
    claude = mock_claude(monkeypatch, fri_agent_model,
                         response(SimpleNamespace(type='text', text='{"answer":"ok"}')))
    plan = []
    records = ['removed before plan', 'removed before Claude', 'current']

    def overloaded(request):
        plan.append(json.loads(request.content)['input'][0]['content'])
        return httpx.Response(503)

    async def ready(provider):
        records.pop(0)  # Learning and archive fences drop withdrawn rows in place.
        return True

    value, _, status = asyncio.run(analyze(
        chat_for(overloaded), 'Check.', {'messages': records}, 'gpt-6-luna', 'low', obj({'answer': STRING}),
        provider_config={'provider': 'chatgpt'}, ready=ready))
    assert (value, status) == ({'answer': 'ok'}, 'completed')
    assert [json.loads(payload) for payload in plan] == [{'messages': ['removed before Claude', 'current']}]
    assert [json.loads(request['messages'][0]['content']) for request in claude] == [{'messages': ['current']}]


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
    assert all(tool['allowed_callers'] == ['direct'] for tool in first['tools'])
    assert set(json.loads(first['messages'][0]['content'])) == {'utc_date', 'question'}
    assert second['messages'][1] == {'role': 'assistant', 'content': (search,)}
    assert ready.await_count == 2


def test_web_provider_guard_after_pause_keeps_cost_and_never_switches(monkeypatch):
    search = SimpleNamespace(type='web_search_tool_result', content=['verified'])
    sent = mock_claude(monkeypatch, fri_web, response(search, stop='pause_turn'))
    plan = []
    chat = chat_for(lambda request: plan.append(request) or httpx.Response(500))
    ready = AsyncMock(side_effect=[True, Failover('billing')])
    recorded = []
    _, counters, status = asyncio.run(fri_web.lookup(
        chat, 'What happened?', 'gpt-6-luna', 'low', ready=ready, provider_config={'provider': 'claude'},
        record=lambda provider, model, effort, attempt, failover: recorded.append(attempt.cost_micros)))
    assert status == 'incomplete' and counters['output_tokens'] == 10
    assert len(sent) == 1 and not plan
    assert recorded == [10015]


@pytest.mark.parametrize('failure', [AuthorErased(), GateClosed('lookup disabled'), TurnUnreachable('down'),
                                     asyncio.CancelledError()])
def test_web_records_incurred_usage_when_a_continuation_raises(monkeypatch, failure):
    search = SimpleNamespace(type='web_search_tool_result', content=['verified'])
    sent = mock_claude(monkeypatch, fri_web, response(search, stop='pause_turn'))
    plan, record = Mock(), Mock()
    ready = AsyncMock(side_effect=[True, failure])
    with pytest.raises(type(failure)) as raised:
        asyncio.run(fri_web.lookup(
            chat_for(plan), 'What happened?', 'gpt-6-luna', 'low', ready=ready,
            provider_config={'provider': 'claude'}, record=record))
    assert raised.value is failure and len(sent) == 1
    plan.assert_not_called()
    record.assert_called_once()
    provider, model, effort, attempt, reason = record.call_args.args
    assert (provider, model, effort, reason) == ('claude', 'claude-haiku-5-5', 'low', None)
    assert attempt.status == 'interrupted' and attempt.cost_micros == 10015
    assert attempt.counters['output_tokens'] == 10


def test_claude_continuity_eval_reports_research_and_refinement_spend(monkeypatch):
    search = SimpleNamespace(type='web_search_tool_result', content=['verified'])
    text = SimpleNamespace(type='text', text='Public answer.',
                           citations=[SimpleNamespace(url='https://example.org/source')])
    answer = response(search, text, model='claude-sonnet-5-5')
    sent = mock_claude(monkeypatch, fri_web, answer, answer)
    chat = chat_for(lambda request: pytest.fail('A forced Claude research eval cannot send to the plan'))
    chat.force_provider, chat.claude_chat_model = 'claude', 'claude-sonnet-5-5'

    async def reply(_, context):
        if context.get('action_result', {}).get('answer') == 'Public answer.' and 'web_refine' in context['actions']:
            return ChatResult(status='completed', action={'kind': 'web_refine'})
        return ChatResult(status='completed', reply='fixture answer')
    chat.respond = reply

    async def evaluate():
        return {case['name']: result async for case, result in
                fri_continuity_eval.evaluate(chat, 'gpt-6.1-sol', 'high', '')}
    results = asyncio.run(evaluate())
    assert [request['model'] for request in sent] == ['claude-sonnet-5-5'] * 2
    for name in ('live_public_research', 'live_refinement'):
        result = results[name]
        assert (result.provider, result.model, result.effort) == ('claude', 'claude-sonnet-5-5', 'high')
        assert result.cost_micros == 10300 and result.counters['output_tokens'] == 10


PAGE = 'https://example.org/article'


def fetch_result(url=PAGE, data='Opening day is March 26. Tickets go on sale in February.', error=False):
    from anthropic.types.beta import BetaWebFetchToolResultBlock
    content = ({'type': 'web_fetch_tool_result_error', 'error_code': 'url_not_accessible'} if error else
               {'type': 'web_fetch_result', 'url': url, 'retrieved_at': '2026-11-30T00:00:00Z',
                'content': {'type': 'document', 'title': 'Article', 'citations': {'enabled': True},
                            'source': {'type': 'text', 'media_type': 'text/plain', 'data': data}}})
    return BetaWebFetchToolResultBlock.model_validate(
        {'type': 'web_fetch_tool_result', 'tool_use_id': 'srvtoolu_1', 'content': content})


def passage(index=0, quoted='Opening day is March 26.'):
    from anthropic.types.beta import BetaTextBlock
    return BetaTextBlock.model_validate({'type': 'text', 'text': 'Opening day is March 26.', 'citations': [
        {'type': 'char_location', 'document_index': index, 'document_title': 'Article', 'start_char_index': 0,
         'end_char_index': 24, 'cited_text': quoted}]})


def web_lookup(monkeypatch, *responses):
    mock_claude(monkeypatch, fri_web, *responses)
    chat = chat_for(lambda request: httpx.Response(500))
    return asyncio.run(fri_web.lookup(chat, 'When is opening day?', 'gpt-6-luna', 'low',
                                      ready=AsyncMock(return_value=True), provider_config={'provider': 'claude'}))


def test_a_passage_from_the_one_fetched_page_cites_that_page_across_a_pause(monkeypatch):
    result, _, status = web_lookup(monkeypatch, response(fetch_result(), stop='pause_turn'), response(passage()))
    assert status == 'completed' and result['sources'] == [PAGE]


@pytest.mark.parametrize('blocks', [
    (fetch_result(), passage(index=1)),  # An index past the one page.
    (fetch_result(), passage(quoted='Opening day is April 1.')),  # Not on the page.
    (fetch_result(), passage(quoted=' ')),
    (fetch_result(), fetch_result(url='https://example.net/other'), passage()),  # Which page is ambiguous.
    (fetch_result(error=True), fetch_result(), passage()),  # A failed fetch may or may not take an index.
    (fetch_result(error=True), passage()),
    (fetch_result(url='http://127.0.0.1/private'), passage()),
    (fetch_result(), SimpleNamespace(type='text', text='Opening day is March 26.', citations=[SimpleNamespace(
        type='char_location', cited_text='Opening day is March 26.')])),  # No index.
])
def test_a_passage_citation_that_does_not_map_to_one_verified_public_page_fails_closed(monkeypatch, blocks):
    result, _, status = web_lookup(monkeypatch, response(*blocks))
    assert status == 'invalid_output' and 'sources' not in result


def test_claude_attribution_binds_only_the_final_answer_block(monkeypatch):
    search = SimpleNamespace(type='web_search_tool_result', content=['verified'])
    cite = SimpleNamespace(url='https://example.org/source')
    text = SimpleNamespace(type='text', text='Maybe the answer.', citations=[cite])
    mock_claude(monkeypatch, fri_web, response(search, text), response(search, text, text))
    chat = chat_for(lambda request: httpx.Response(500))
    args, options = (chat, 'Question?', 'gpt-6-luna', 'low'), {'provider_config': {'provider': 'claude'}}
    result, _, _ = asyncio.run(fri_web.lookup(*args, **options))
    assert result.attribution == ('Maybe the answer.', cite.url)
    assert asyncio.run(fri_web.lookup(*args, previous=result, **options))[0].attribution is None


@pytest.mark.parametrize('terminal', [True, False, 'part'])
def test_responses_refusal_wins_over_prior_text(terminal):
    from test_claude_fallback import REPLY, chat, context, sse

    from fri.fri_chat import REFUSED
    events = [{'type': 'response.output_text.delta', 'delta': json.dumps(REPLY)}]
    if terminal is not True:
        events.append({'type': 'response.content_part.added', 'part': {'type': 'refusal'}} if terminal == 'part' else {'type': 'response.refusal.delta', 'delta': 'no'})
    final = {'usage': {'input_tokens': 3}, 'output': ([{'type': 'message', 'content': [{'type': 'refusal'}]}]
                                                       if terminal is True else [])}
    events.append({'type': 'response.completed', 'response': final})
    result = asyncio.run(chat((200, sse(*events))).respond('hi', context()))
    assert (result.error, result.failover, result.reply, result.counters['input_tokens']) == (REFUSED, 'refusal', '', 3)
