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
from fri.fri_provider import Failover, request_ceiling, settlement_micros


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


@pytest.mark.parametrize('case', [
    'claude', 'fallback', 'withdrawn', 'exhausted', 'refusal', 'redirect', 'claude_redirect', 'unpriced'])
def test_metered_background_transport(tmp_path, monkeypatch, case):
    import anthropic
    from test_claude_fallback import claude_sse, sse

    from fri.kernel.budget import CAPS, Budget, month
    from fri.state.provider_budget import ProviderBudget
    from fri.state.store import Store

    sdk_http = pytest.importorskip('httpx2')
    store = Store(tmp_path / 'budget.db')
    budget = Budget(ProviderBudget(store))
    with store.connection() as db:
        db.executemany('INSERT INTO provider_budget_opening VALUES (?,?,?,?,0)',
                       [(scope, month(), cap if case == 'exhausted' else 0, 1) for scope, cap in CAPS.items()])
    calls = []
    value, data = {'answer': 'ok'}, {'current': 'before readiness'}

    def rows():
        with store.connection() as db:
            return [tuple(row) for row in db.execute(
                'SELECT scope,state,actual,billed_month FROM provider_budget_attempt ORDER BY rowid')]

    async def ready(provider):
        assert rows()[-1][:3] == (provider, 'pending', None)
        data['current'] = provider
        return not (case == 'withdrawn' and provider == 'openai')

    def claude(request):
        body = json.loads(request.content)
        assert request.url.host == 'api.anthropic.com' and request.headers['authorization'] == 'Bearer synthetic'
        assert body['max_tokens'] == 6000 and body['service_tier'] == 'standard_only' and 'tools' not in body
        assert json.loads(body['messages'][0]['content']) == {'current': 'claude'}
        calls.append('claude')
        if case != 'claude':
            return sdk_http.Response(307 if case == 'claude_redirect' else 503,
                                     headers={'location': 'https://example.invalid/'})
        return sdk_http.Response(200, text=claude_sse(json.dumps(value), 'message_stop', speed='standard',
            inference_geo='global', service_tier='standard', server_tool_use={'web_search_requests': 0, 'web_fetch_requests': 0},
            cache_creation_input_tokens=0, cache_read_input_tokens=0,
            cache_creation={'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0}))

    def responses(request):
        body = json.loads(request.content)
        assert request.url.host == 'api.openai.com' and request.headers['authorization'] == 'Bearer synthetic'
        assert body['service_tier'] == 'default' and body['truncation'] == 'disabled' and 'tools' not in body
        assert json.loads(body['input'][0]['content']) == {'current': 'openai'}
        calls.append('openai')
        if case == 'redirect':
            return httpx.Response(307, headers={'location': 'https://example.invalid/'})
        terminal = dict(model=body['model'], service_tier='default', tool_usage={}, usage=dict(
            input_tokens=10, output_tokens=3, total_tokens=13, input_tokens_details=dict(
                cached_tokens=0, cache_write_tokens=0), output_tokens_details=dict(reasoning_tokens=1)))
        delta = {'type': 'response.output_text.delta', 'delta': json.dumps(value)}
        refusal = [{'type': 'response.content_part.added', 'part': {'type': 'refusal'}}] if case == 'refusal' else []
        return httpx.Response(200, text=sse(delta, *refusal, {'type': 'response.completed', 'response': terminal}))

    client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient',
                        lambda **options: client(transport=sdk_http.MockTransport(claude), **options))
    instance = Chat(None, httpx.MockTransport(responses), reply_budget=budget,
                    reply_keys={'claude': 'synthetic', 'openai': 'synthetic'})
    model = 'unpriced' if case == 'unpriced' else 'gpt-6.2-sol'
    run = analyze(instance, 'Check.', data, model, 'low', obj({'answer': STRING}), ready=ready, metered=True)
    result, _, status = asyncio.run(run)
    expected = {'withdrawn': 'erased', 'claude': 'completed', 'fallback': 'completed'}.get(case, 'failed')
    assert (result, status) == (value if expected == 'completed' else {}, expected)
    assert calls == ([] if case in ('exhausted', 'unpriced')
                     else ['claude'] if case in ('claude', 'claude_redirect', 'withdrawn') else ['claude', 'openai'])
    if case == 'claude':
        assert rows() == [('claude', 'pending', '192', None)]
    if case in ('fallback', 'refusal', 'withdrawn'):
        assert rows()[-1] == (('openai', 'released', None, None) if case == 'withdrawn' else
                              ('openai', 'pending', '50', None))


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


def priced_terms(provider, model, role='reply'):
    common = dict(provider=provider, model=model, role=role, region='global', tools=[], unpriced_fees=False)
    if provider == 'openai':
        return dict(common, service_tier='default', cache_ttl='30m', stateless=True,
                    truncation='disabled', max_output_tokens=128000)
    web = {'initial': (3, 2), 'refine': (2, 1)}.get(role)
    if web:
        common['tools'] = [dict(type='web_search_20260209', allowed_callers=['direct'], max_uses=web[0]),
                           dict(type='web_fetch_20260209', allowed_callers=['direct'], max_uses=web[1],
                                max_content_tokens=8000)]
    return dict(common, speed='standard', cache_ttl='5m', managed_fallback=False,
                sampling_iterations=10 if web else 1,
                max_output_tokens=5000 if web else 6000 if role == 'analysis' else 16000)
def final_usage(provider, model):
    common = dict(effective_model=model, effective_tier='standard' if provider == 'claude' else 'default',
                  final=True, input=100, output=10, read=20, written=30)
    return dict(common, write_5m=30, write_1h=0, searches=0) if provider == 'claude' else dict(
        common, write_30m=30, write_12h=0, reasoning=5, total=110)
def test_raw_terminal_refuses_unpriced_tools():
    from fri.fri_provider import terminal_cost
    terms = priced_terms('openai', 'gpt-6.2-sol')
    raw = {'model': terms['model'], 'service_tier': 'default', 'tool_usage': {}, 'usage': {
        'input_tokens': 922001, 'output_tokens': 128000, 'total_tokens': 1050001,
        'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 922001,
                                 'cache_write_tokens_details': {'ttl_30m_tokens': 922001, 'ttl_12h_tokens': 0}},
        'output_tokens_details': {'reasoning_tokens': 5}}}
    assert terminal_cost(terms, {**raw, 'output': [{'type': 'message', 'content': [{'type': 'refusal'}]}, {'type': 'reasoning'}]}, complete=True) == 6530005
    for change in ({'tool_usage': None}, {'tool_usage': {'web_search': {'num_requests': 1}}}, {'tool_usage': {'web_search': {'num_requests': True}}}, {'tool_usage': {'other': {}}}, {'output': [{'type': 'web_search_call'}]}, {'output': None}, {'output': [{}]}, {'output': [{'type': 'message'}]}, {'output': [{'type': 'message', 'content': [{'type': 'tool'}]}]}):
        assert terminal_cost(terms, {**raw, **change}, complete=True) is None
    terms = priced_terms('claude', 'claude-opus-5-5')
    data = {'speed': 'standard', 'inference_geo': 'global', 'service_tier': 'standard', 'server_tool_use': {}, 'input_tokens': 100, 'output_tokens': 10, 'cache_read_input_tokens': 20, 'cache_creation_input_tokens': 30,
            'cache_creation': {'ephemeral_5m_input_tokens': 30, 'ephemeral_1h_input_tokens': 0}}
    assert terminal_cost(terms, {'model': terms['model'], 'usage': data, 'content': [{'type': 'text'}, {'type': 'thinking'}, {'type': 'redacted_thinking'}]}, complete=True) == 754
    for change in ({'usage': {**data, 'server_tool_use': None}}, {'usage': {**data, 'server_tool_use': {'web_fetch_requests': 1}}}, {'usage': {**data, 'server_tool_use': {'web_search_requests': True}}}, {'usage': {**data, 'server_tool_use': {'unknown': 0}}}, {'content': [{'type': 'server_tool_use'}]}, {'content': None}, {'content': [{}]}):
        assert terminal_cost(terms, {'model': terms['model'], 'usage': data, **change}, complete=True) is None


@pytest.mark.parametrize('role', ['reply', 'flat_retry', 'analysis'])
@pytest.mark.parametrize('present', [True, False])
def test_claude_tool_free_terminal_without_server_tool_usage(role, present):
    from fri.fri_provider import terminal_cost

    terms = priced_terms('claude', 'claude-opus-5-5', role)
    data = dict(input_tokens=100, output_tokens=10, cache_read_input_tokens=20, cache_creation_input_tokens=30,
                cache_creation={'ephemeral_5m_input_tokens': 30, 'ephemeral_1h_input_tokens': 0},
                inference_geo='global', service_tier='standard', speed='standard', fallback_credit=None,
                iterations=None, output_tokens_details=None)
    if present:
        data['server_tool_use'] = None
    final = dict(id='msg_synthetic', type='message', role='assistant', model=terms['model'], usage=data,
                 content=[{'type': 'text', 'text': 'ok', 'citations': None}], stop_reason='end_turn',
                 stop_sequence=None, stop_details=None, container=None, context_management=None,
                 input_transformations=None, diagnostics=None)
    assert terminal_cost(terms, final, complete=True) == 754
    assert terminal_cost(terms, {**final, 'stop_reason': 'refusal'}, complete=True) == 754
    assert terminal_cost(terms, final, complete=False) is None
    assert terminal_cost(terms, {**final, 'usage': []}, complete=True) is None
    for change in ({'stop_reason': 'pause_turn'}, {'stop_reason': 'tool_use'}, {'stop_reason': 'unknown'},
                   {'stop_reason': None}, {'model': 'claude-sonnet-5-5'}, {'container': {}},
                   {'context_management': {}}, {'input_transformations': []}, {'diagnostics': {}},
                   {'unknown': 0}, {'content': [{'type': 'server_tool_use'}]},
                   {'content': [{'type': 'text', 'text': 'ok', 'unknown': 0}]},
                   {'content': [{'type': 'text', 'citations': []}]}):
        assert terminal_cost(terms, {**final, **change}, complete=True) is None
    for change in ({'server_tool_use': {'web_search_requests': 1}}, {'server_tool_use': {'web_search_requests': True}},
                   {'server_tool_use': {'unknown': 0}}, {'fallback_credit': {}}, {'unknown': 0},
                   {'iterations': []}, {'output_tokens_details': {'thinking_tokens': 11}},
                   {'output_tokens_details': {'thinking_tokens': 1, 'unknown': 0}}, {'input_tokens': True}):
        assert terminal_cost(terms, {**final, 'usage': {**data, **change}}, complete=True) is None
    for change in ({'tools': [{'type': 'web_search'}]}, {'managed_fallback': True}, {'sampling_iterations': 2}):
        assert terminal_cost({**terms, **change}, final, complete=True) is None
    for web_role in ('initial', 'refine'):
        assert terminal_cost(priced_terms('claude', terms['model'], web_role), final, complete=True) is None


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

@pytest.mark.parametrize('mode', ['image', 'cache'])
def test_raw_terminal_native_zero_shapes(mode):
    from fri.fri_provider import terminal_cost
    terms = priced_terms('openai', 'gpt-6.2-sol')
    image = {'input_tokens': 0, 'input_tokens_details': {'image_tokens': 0, 'text_tokens': 0},
             'output_tokens': 0, 'total_tokens': 0}
    inputs = {'cached_tokens': 0, 'cache_write_tokens': 0}
    final = {'model': terms['model'], 'service_tier': 'default', 'tool_usage': {'image_gen': image},
             'usage': {'input_tokens': 10, 'input_tokens_details': inputs, 'output_tokens': 3,
                       'output_tokens_details': {'reasoning_tokens': 1}, 'total_tokens': 13}}
    if mode == 'image':
        inputs['cache_write_tokens_details'] = {'ttl_30m_tokens': 0, 'ttl_12h_tokens': 0}
    else:
        final['tool_usage'] = {}
    assert terminal_cost(terms, final, complete=True) == 50
    inputs.pop('cache_write_tokens_details', None)
    for extra in ({'cached_tokens': 0}, {'output_tokens_details': {'image_tokens': 0, 'text_tokens': 0}},
                  {'cached_tokens_details': {'cached_image_tokens': 0, 'cached_text_tokens': 0}}):
        assert terminal_cost(terms, {**final, 'tool_usage': {'image_gen': {**image, **extra}}}, complete=True) == 50
    for bad in ({'input_tokens': True}, {'input_tokens': 1}, {'input_tokens': 0.0}, {'total_tokens': None}, {'unknown': 0},
                {'input_tokens_details': {'image_tokens': 0}}, {'output_tokens_details': {'image_tokens': False, 'text_tokens': 0}},
                {'cached_tokens_details': {'cached_image_tokens': 0, 'unknown': 0}}):
        assert terminal_cost(terms, {**final, 'tool_usage': {'image_gen': {**image, **bad}}}, complete=True) is None
    assert terminal_cost(terms, {**final, 'tool_usage': {'image_gen': {'input_tokens': 0}}}, complete=True) is None
    for bad in (True, 1, None):
        assert terminal_cost(terms, {**final, 'usage': {**final['usage'], 'input_tokens_details': {**inputs, 'cache_write_tokens': bad}}}, complete=True) is None
    for bad in (None, {}, {'ttl_30m_tokens': 0, 'ttl_12h_tokens': 0, 'unknown': 0}):
        assert terminal_cost(terms, {**final, 'usage': {**final['usage'], 'input_tokens_details': {**inputs, 'cache_write_tokens_details': bad}}}, complete=True) is None

def test_pricing_ceilings_for_each_supported_shape():
    for model, reply, analysis, web in [('claude-opus-5-5', 5320000, 5120000, 50130000),
                                        ('claude-sonnet-5-5', 2660000, 2560000, 25080000),
                                        ('claude-haiku-5-5', 665000, 640000, 6292500)]:
        for role, expected in [('reply', reply), ('flat_retry', reply), ('analysis', analysis),
                               ('initial', web), ('refine', web - 10000)]:
            assert request_ceiling(priced_terms('claude', model, role)) == expected
    for model, expected in [('gpt-6.2-sol', 6530000), ('gpt-6.1-sol', 7170000),
                            ('gpt-6.1-terra', 3585000), ('gpt-6-luna', 358500)]:
        for role in ('reply', 'analysis'):
            assert request_ceiling(priced_terms('openai', model, role)) == expected

def test_settlement_prices_cache_thresholds_and_hidden_output_once():
    model = 'claude-haiku-5-5'
    terms, usage = priced_terms('claude', model), final_usage('claude', model)
    assert settlement_micros(terms, usage) == 19
    usage.update(input=99950, read=20, written=30, write_5m=30, output=0)
    assert settlement_micros(terms, usage) == 9999
    usage['input'] += 1
    assert settlement_micros(terms, usage) == 49996
    model = 'gpt-6.2-sol'
    terms, usage = priced_terms('openai', model), final_usage('openai', model)
    assert settlement_micros(terms, usage) == 277
    usage.update(input=272000, read=20, written=30, output=10, total=272010)
    assert settlement_micros(terms, usage) == 544077
    usage.update(input=272001, total=272011)
    assert settlement_micros(terms, usage) == 1088108
    usage.update(input=922001, output=128000, read=0, written=922001, write_30m=922001, reasoning=0, total=1050001)
    assert settlement_micros(terms, usage) == 6530005
    terms, usage = priced_terms('claude', 'claude-opus-5-5', 'initial'), final_usage('claude', 'claude-opus-5-5')
    for searches in (3, 4):
        assert settlement_micros(terms, {**usage, 'searches': searches}) == 754 + 10000 * searches

def test_pricing_rejects_unverified_terms_and_usage():
    terms = priced_terms('claude', 'claude-opus-5-5', 'initial')
    for change in ({'sampling_iterations': 9}, {'managed_fallback': True}, {'unpriced_fees': True},
                   {'tools': []}, {'max_output_tokens': True}):
        assert request_ceiling({**terms, **change}) is None
    changed = priced_terms('claude', 'claude-opus-5-5', 'initial')
    changed['tools'][0]['type'] = 'web_search_older'
    assert request_ceiling(changed) is None
    assert request_ceiling(priced_terms('openai', 'gpt-6.2-sol', 'initial')) is None
    for provider, model in [('claude', 'claude-opus-5-5'), ('openai', 'gpt-6.2-sol')]:
        terms, usage = priced_terms(provider, model), final_usage(provider, model)
        for change in ({'effective_model': 'other'}, {'effective_tier': 'auto'}, {'final': False},
                       {'input': True}, {'output': -1}, {'written': 31}):
            assert settlement_micros(terms, {**usage, **change}) is None
        incomplete = usage.copy()
        del incomplete['read']
        assert settlement_micros(terms, incomplete) is None
    assert settlement_micros(terms, {**usage, 'reasoning': 11}) is None
    assert settlement_micros(terms, {**usage, 'total': 111}) is None
    assert settlement_micros(terms, {**usage, 'read': 101}) is None


@pytest.mark.parametrize('refine', [False, True])
def test_metered_web_wire_and_separate_continuation_permits(tmp_path, monkeypatch, refine):
    import anthropic
    from test_claude_fallback import claude_sse, sse

    from fri.kernel.budget import CAPS, Budget, month
    from fri.state.provider_budget import ProviderBudget
    from fri.state.store import Store

    sdk_http = pytest.importorskip('httpx2')
    store = Store(tmp_path / 'web-budget.db')
    budget = Budget(ProviderBudget(store))
    with store.connection() as db:
        db.executemany('INSERT INTO provider_budget_opening VALUES (?,?,?,?,0)',
                       [(scope, month(), 0, 1) for scope in CAPS])
    calls = []
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.host == 'api.anthropic.com'
        assert body['model'] == 'claude-opus-5-5'
        assert set(body) == {'model', 'max_tokens', 'system', 'messages', 'output_config', 'tools',
                             'inference_geo', 'service_tier', 'speed', 'stream'} and body['stream'] is True
        assert (body['inference_geo'], body['service_tier'], body['speed'], body['max_tokens']) == (
            'global', 'standard_only', 'standard', 5000)
        assert body['tools'] == [
            {'type': 'web_search_20260209', 'allowed_callers': ['direct'], 'max_uses': 2 if refine else 3,
             'name': 'web_search'},
            {'type': 'web_fetch_20260209', 'allowed_callers': ['direct'], 'max_uses': 1 if refine else 2, 'name': 'web_fetch',
             'max_content_tokens': 8000, 'citations': {'enabled': True}}]
        stream = claude_sse('partial' if len(calls) == 1 else 'answer', 'message_stop', speed='standard',
            inference_geo='global', service_tier='standard', server_tool_use={'web_search_requests': 1, 'web_fetch_requests': 0},
            cache_creation_input_tokens=0, cache_read_input_tokens=0,
            cache_creation={'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0})
        if len(calls) == 1:
            stream = stream.replace('"end_turn"', '"pause_turn"')
            block = {'type': 'content_block_start', 'index': 1, 'content_block': {
                'type': 'web_search_tool_result', 'tool_use_id': 'srvtoolu_1', 'content': [
                    {'type': 'web_search_result', 'url': 'https://example.org/source', 'title': 'Source',
                     'encrypted_content': 'synthetic', 'page_age': None}]}}
            marker = 'event: message_delta\n'
            stream = stream.replace(marker, 'event: content_block_start\n' + sse(block) +
                                    'event: content_block_stop\n' + sse({'type': 'content_block_stop', 'index': 1}) + marker)
        else:
            citation = {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'citations_delta', 'citation': {
                'type': 'web_search_result_location', 'url': 'https://example.org/source', 'title': 'Source',
                'cited_text': 'answer', 'encrypted_index': 'synthetic'}}}
            marker = 'event: content_block_stop\n'
            stream = stream.replace(marker, 'event: content_block_delta\n' + sse(citation) + marker, 1)
        return sdk_http.Response(200, text=stream)

    client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient',
                        lambda **options: client(transport=sdk_http.MockTransport(handler), **options))
    chat = Chat(None, reply_budget=budget, reply_keys={'claude': 'synthetic'})
    ready = AsyncMock(return_value=True)
    previous = {'answer': 'old', 'sources': ['https://example.org']} if refine else None
    result, _, status = asyncio.run(fri_web.lookup(chat, 'Public question?', 'gpt-6.2-sol', 'low', ready=ready,
                                                   previous=previous, metered=True))
    assert status == 'completed' and result['answer'] == 'answer' and result['sources'] == ['https://example.org/source']
    assert len(calls) == ready.await_count == 2
    assert calls[1]['messages'][-1]['role'] == 'assistant'
    with store.connection() as db:
        rows = list(db.execute('SELECT scope,state,actual FROM provider_budget_attempt ORDER BY rowid'))
    assert [tuple(row) for row in rows] == [('claude', 'pending', '10192'), ('claude', 'pending', '10192')]


def test_metered_web_terminal_usage_is_fail_closed():
    from fri.fri_provider import terminal_cost
    terms = request_ceiling({'provider': 'claude', 'model': 'claude-haiku-5-5', 'role': 'initial'}, build=True)
    data = dict(input_tokens=100, output_tokens=10, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                cache_creation={'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0},
                inference_geo='global', speed='standard', service_tier='standard',
                server_tool_use={'web_search_requests': 2, 'web_fetch_requests': 1})
    final = {'model': terms['model'], 'content': [{'type': 'text', 'text': 'ok'}], 'usage': data}
    assert terminal_cost(terms, final, complete=True) == 20015
    iteration = {'type': 'message', 'model': terms['model'], 'input_tokens': 100, 'output_tokens': 10,
                 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'cache_creation': None}
    assert terminal_cost(terms, {**final, 'usage': {**data, 'iterations': [iteration]}}, complete=True) == 20015
    assert terminal_cost(terms, {**final, 'usage': {**data, 'iterations': [{**iteration, 'output_tokens': 9}]}},
                         complete=True) is None
    long_usage = {**data, 'input_tokens': 100001, 'iterations': [{**iteration, 'input_tokens': 100001}]}
    assert terminal_cost(terms, {**final, 'usage': long_usage}, complete=True) == 70026
    assert terminal_cost(terms, {**final, 'usage': {**data, 'cache_creation': None}}, complete=True) == 20015
    overage = {**data, 'server_tool_use': {'web_search_requests': 9, 'web_fetch_requests': 0}}
    assert terminal_cost(terms, {**final, 'usage': overage}, complete=True) == 90015
    for changed in ({'server_tool_use': {'web_search_requests': True}}, {'iterations': [{'type': 'compaction'}]},
                    {'input_tokens': 100001}, {'fallback_credit': {'amount': 1}}, {'unexpected': 1}):
        assert terminal_cost(terms, {**final, 'usage': {**data, **changed}}, complete=True) is None
    assert terminal_cost(terms, {**final, 'content': [{'type': 'server_tool_use', 'name': 'code_execution'}]},
                         complete=True) is None


@pytest.mark.parametrize('case', ['withdrawn', 'refusal', 'redirect', 'exhausted', 'missing_key', 'refine',
                                  'cheaper', 'continuation_denied', 'unpriced', 'unconfirmed', 'cache_unknown', 'overage',
                                  'openai_denied'])
def test_metered_web_denials_and_refine(tmp_path, monkeypatch, case):
    import anthropic
    from test_claude_fallback import claude_sse

    from fri.kernel.budget import CAPS, Budget, month
    from fri.state.provider_budget import ProviderBudget
    from fri.state.store import Store

    sdk_http = pytest.importorskip('httpx2')
    store = Store(tmp_path / 'web-budget.db')
    budget = Budget(ProviderBudget(store))
    with store.connection() as db:
        db.executemany('INSERT INTO provider_budget_opening VALUES (?,?,?,?,0)',
                       [(scope, month(), cap if case == 'exhausted' else 90_000_000 if case == 'cheaper' and
                         scope == 'claude' else 0, 1) for scope, cap in CAPS.items()])
    calls = []
    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if case == 'redirect':
            return sdk_http.Response(307, headers={'location': 'https://example.invalid'})
        stream = claude_sse('unsafe partial', 'message_stop', speed='standard', inference_geo='global',
            service_tier='standard', server_tool_use={'web_search_requests': 1, 'web_fetch_requests': 0},
            cache_creation_input_tokens=10 if case == 'cache_unknown' else 0, cache_read_input_tokens=0,
            cache_creation=None if case == 'cache_unknown' else {
                'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0})
        if case == 'overage':
            stream = stream.replace('"input_tokens": 3', '"input_tokens": 12600000')
        reason = 'pause_turn' if case in ('withdrawn', 'continuation_denied') else 'refusal' if case == 'refusal' else 'end_turn'
        if case == 'continuation_denied':
            with store.connection() as db:
                db.execute("UPDATE provider_budget_opening SET amount=90000000 WHERE scope='claude'")
        if case == 'cheaper':
            stream = stream.replace('claude-opus-5-5', 'claude-haiku-5-5')
        return sdk_http.Response(200, text=stream.replace('"end_turn"', json.dumps(reason)))
    client = anthropic.DefaultAsyncHttpxClient
    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient',
                        lambda **options: client(transport=sdk_http.MockTransport(handler), **options))
    chat = Chat(None, httpx.MockTransport(lambda _: pytest.fail('OpenAI web egress')), reply_budget=budget,
                reply_keys={} if case == 'missing_key' else {'claude': 'synthetic'})
    chat.headers = AsyncMock(side_effect=AssertionError('subscription sign-in'))
    ready = AsyncMock(side_effect={'withdrawn': [True, False], 'unconfirmed': [None]}.get(case, [True, True]))
    previous = {'answer': 'old answer', 'sources': ['https://example.org'], 'private': 'excluded'} if case == 'refine' else None
    config = {'unpriced': {'claude_chat_model': 'unpriced-model'},
              'openai_denied': {'claude_spend_guard': True}}.get(case)
    result, _, status = asyncio.run(fri_web.lookup(chat, 'Question?', 'gpt-6.2-sol', 'low', ready=ready,
                                                   previous=previous, provider_config=config, metered=True))
    chat.headers.assert_not_awaited()
    assert 'error' in result
    assert status == ('erased' if case in ('withdrawn', 'unconfirmed') else 'incomplete' if case == 'refusal' else
                      'invalid_output' if case in ('refine', 'cheaper', 'cache_unknown', 'overage') else 'failed')
    assert len(calls) == (0 if case in ('exhausted', 'missing_key', 'unpriced', 'unconfirmed', 'openai_denied') else 1)
    if case == 'refine':
        assert [tool['max_uses'] for tool in calls[0]['tools']] == [2, 1]
        assert json.loads(calls[0]['messages'][0]['content'])['earlier_public_result'] == {
            'answer': 'old answer', 'sources': ['https://example.org']}
    if case == 'withdrawn':
        with store.connection() as db:
            rows = [tuple(row) for row in db.execute('SELECT state,actual FROM provider_budget_attempt ORDER BY rowid')]
        assert rows == [('pending', '10192'), ('released', None)]
    if case == 'cheaper':
        assert calls[0]['model'] == 'claude-haiku-5-5'
    if case == 'continuation_denied':
        with store.connection() as db:
            rows = [tuple(row) for row in db.execute('SELECT state FROM provider_budget_attempt ORDER BY rowid')]
        assert rows == [('pending',), ('released',)]
    if case in ('unpriced', 'unconfirmed', 'cache_unknown', 'overage', 'openai_denied', 'refusal'):
        with store.connection() as db:
            rows = [tuple(row) for row in db.execute('SELECT state,actual FROM provider_budget_attempt')]
            stopped = db.execute("SELECT stopped FROM provider_budget_opening WHERE scope='claude'").fetchone()[0]
        assert rows == {
            'unpriced': [], 'openai_denied': [], 'unconfirmed': [('released', None)],
            'cache_unknown': [('pending', None)], 'overage': [('pending', '50410180')],
            'refusal': [('pending', '10192')],
        }[case]
        assert stopped == (case == 'overage')
