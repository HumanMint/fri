import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import CONTEXT, actor, event, headers
from compat_tests.test_fri_chat import call_event
from fri.fri_actions import Actions
from fri.fri_chat import Chat, ChatResult
from fri.fri_web import cite_reply, lookup
from fri.state.fri_pending import research_query
from fri.state.web_policy import excerpt
from fri.web_policy import public_query


def search_events(kind='completed', *, searched=True, cited=True):
    source = {'type': 'url_citation', 'url': 'https://www.python.org/downloads/', 'title': 'Python'}
    items = ([{'type': 'web_search_call', 'id': 'ws1', 'status': 'completed'}] if searched else [])
    items += [{'type': 'message', 'id': 'msg1', 'content': [{'type': 'output_text',
               'text': 'A sourced answer.', 'annotations': [source] if cited else []}]}]
    return [{'type': 'response.output_item.done', 'item': i} for i in items] + [
        {'type': 'response.'+kind, 'response': {'output': [], 'usage': {'input_tokens': 120, 'output_tokens': 40}}}]


def transport(stream):
    return httpx.MockTransport(lambda _: httpx.Response(200,
        text=''.join('data: '+json.dumps(e)+'\n\n' for e in stream)))


def test_live_lookup_uses_subscription_and_only_public_topic():
    def handle(request):
        data = json.loads(request.content)
        assert request.headers['Authorization'] == 'Bearer plan-token'
        assert data['tools'] == [{'type': 'web_search', 'external_web_access': True}]
        assert data['store'] is False and data['stream'] is True
        assert not set(data) & {'max_tool_calls', 'max_output_tokens', 'previous_response_id', 'temperature'}
        assert len(data['input']) == 1 and 'Python release' in data['input'][0]['content']
        return httpx.Response(200, text=''.join('data: '+json.dumps(e)+'\n\n' for e in search_events()))
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-token'), httpx.MockTransport(handle))
    result, counters, status = asyncio.run(lookup(chat, 'Python release', 'gpt-6.1-sol', 'high'))
    assert status == 'completed' and result['live_access'] and counters['input_tokens'] == 120
    assert result['sources'] == ['https://www.python.org/downloads/']
    reply = cite_reply('x'*1800, result)
    assert len(reply) <= 1800 and 'source 1' not in reply
    assert result['sources'][0] in cite_reply('here you go', result, include_sources=True)


@pytest.mark.parametrize('kind,searched,cited', [('failed', True, True), ('incomplete', True, True),
    ('interrupted', True, True), ('completed', False, True), ('completed', True, False)])
def test_web_requires_completed_search_and_provider_citation(kind, searched, cited):
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan'), transport(search_events(kind, searched=searched, cited=cited)))
    result, _, status = asyncio.run(lookup(chat, 'Python', 'model', 'high'))
    assert status != 'completed' and 'error' in result and 'answer' not in result


def test_web_call_limit_and_denial_do_not_reveal_unverified_text():
    stream = [{'type': 'response.output_item.added', 'item': {'id': str(i), 'type': 'web_search_call'}} for i in range(6)]
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan'), transport(stream+search_events()))
    result, _, status = asyncio.run(lookup(chat, 'Python', 'model', 'high'))
    assert status == 'incomplete' and 'answer' not in result
    chat.transport = httpx.MockTransport(lambda _: httpx.Response(403, json={'error': {'message': 'private diagnostic'}}))
    result, _, status = asyncio.run(lookup(chat, 'Python', 'model', 'high'))
    assert status == 'failed' and 'private diagnostic' not in str(result)


@pytest.mark.parametrize('query', ['member@private.com', 'owner 123456789012345678',
    'http://127.0.0.1/config', 'https://10.0.0.1', 'http://metadata.google.internal',
    'https://user:pass@example.com', 'token=private', 'ghp_abcdefghijklmno', 'localhost secrets'])
def test_web_queries_reject_private_identifiers_and_local_addresses(query):
    assert not public_query(query, 'fri look up '+query)


def test_web_query_cannot_export_a_fact_absent_from_current_message():
    assert not public_query('a saved private fact', 'fri tell me more')
    assert public_query('Python 3.15.0 release', 'fri what changed in Python 3.15.0 release')
    assert public_query('https://www.python.org/downloads/', 'check https://www.python.org/downloads/')


def test_search_action_requires_availability_and_current_exact_topic():
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan'), transport([call_event('web_search', {'query': 'Python release'})]))
    assert asyncio.run(chat.respond('Python release', CONTEXT)).status == 'invalid_output'
    result = asyncio.run(chat.respond('Python release', {**CONTEXT, 'actions': {'web_search': {}}}))
    assert result.action['query'] == 'Python release'


def test_search_action_keeps_context_out_and_records_separate_usage(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        agent.record = AsyncMock()
        actions = Actions(agent, 20, 1, True)
        actions.message, actions.model, actions.effort = 'fri current Python release?', 'gpt-6.1-sol', 'high'
        with patch('fri.fri_actions.lookup', new=AsyncMock(return_value=(
                {'kind': 'web_search', 'sources': ['https://python.org']}, {'input_tokens': 100}, 'completed'))) as search:
            assert 'web_search' in await actions.available()
            assert 'blocked' in await actions.execute({'kind': 'web_search', 'query': 'private saved notes'})
            search.assert_not_awaited()
            result = await actions.execute({'kind': 'web_search', 'query': 'current Python release'})
            assert result['kind'] == 'web_search'
            # Signed in, the turn's last checks run before the request (fri #273).
            search.assert_awaited_once_with(fri.chat, 'current Python release', 'gpt-6.1-sol', 'high',
                                            ready=actions.fenced)
            agent.record.assert_awaited_with('web_search', 'gpt-6.1-sol', 'high', {'input_tokens': 100}, 'completed')
            agent.member.return_value = None
            assert not await actions.valid()
        await fri.close()
    asyncio.run(scenario())


CURLY, STRAIGHT, OWN = 'fri what’s the weather in denver', "what's the weather in denver", 'what’s the weather in denver'


@pytest.mark.parametrize('query,message,own', [
    (STRAIGHT, CURLY, OWN),  # A phone keyboard's apostrophe; the model writes a straight one.
    ('weather in denver', 'fri Weather in DENVER', 'Weather in DENVER'),
    ('weather in denver', 'fri weather  in\tdenver?', 'weather  in\tdenver'),
    ('"blue lantern" release date', 'fri “Blue Lantern”  release date', '“Blue Lantern”  release date'),
    ('"blue lantern" release date', 'fri «Blue Lantern» release date', '«Blue Lantern» release date'),
    ('WEATHER TODAY', 'fri weather\ntoday or Weather Today', 'Weather Today'),  # Never across a line break.
])
def test_web_query_maps_to_the_members_own_text_up_to_case_quotes_and_spacing(query, message, own):
    for mapped in (excerpt(query, message), research_query(query, message)):
        assert mapped == own and mapped in message
    assert excerpt(own, message) is own and research_query(own, message) == own


def test_excerpt_leaves_what_it_cannot_map_for_public_query_to_refuse():
    for query in (None, 3, '', '   ', "what's the weather in boston"):
        assert excerpt(query, CURLY) is query
    assert excerpt(STRAIGHT, None) is STRAIGHT


@pytest.mark.parametrize('query,message', [
    ("what's the weather in boston", CURLY),  # A word that isn't in the message.
    (STRAIGHT, 'fri ya'),  # Only in saved history, notes or nearby chat.
    ("what's the weather", 'fri what’s the\nweather'),  # The member's part spans a line break.
])
def test_web_query_absent_from_the_current_message_is_still_refused(query, message):
    assert excerpt(query, message) is query and research_query(query, message) is None


@pytest.mark.parametrize('query,message', [
    ("what's "+' '.join(['wd']*70), 'fri what’s  '+'  '.join(['wd']*70)),  # Over 240 as they wrote it.
])
def test_mapped_web_query_still_refuses_what_public_query_refuses(query, message):
    mapped = excerpt(query, message)
    assert mapped != query and mapped in message
    assert research_query(query, message) is None


@pytest.mark.parametrize('query,message', [
    ("what's new with nova@example.com", 'fri what’s new with Nova@Example.com'),
    ("what's order 123456789012345678", 'fri what’s ORDER 123456789012345678'),
    ('bearer: abcdefgh', 'fri Bearer:  abcdefgh'),
    ("what's password=lantern", 'fri what’s Password=lantern'),
    ('my secret: lantern', 'fri my  SECRET: lantern'),
    ("what's token=abcdefgh", 'fri what’s TOKEN=abcdefgh'),
    ('api key=abcdef', '<@99> api  key=abcdef'),
    ('check sk-abcdefghijklmnop', 'fri Check  sk-abcdefghijklmnop'),
    ("what's on http://status.internal/", 'fri what’s on HTTP://status.internal/'),
    ("what's on http://127.0.0.1/config", 'fri what’s on http://127.0.0.1/Config'),
    ("what's on localhost", 'fri what’s on LOCALHOST'),
    ("what's on 10.0.0.1", 'fri what’s  on 10.0.0.1'),
    ("what's the\nweather", 'fri what’s the weather'),
    ("what's "+' '.join(['wd']*120), 'fri what’s '+' '.join(['wd']*120)),
])
def test_model_query_refused_on_its_own_is_never_mapped(query, message):
    assert not public_query(query, query)
    assert excerpt(query, message) is query and research_query(query, message) is None


@pytest.mark.parametrize('query', ['«api key=abcdef»', "'api key=abcdef'"])
def test_a_quote_before_a_secret_word_cannot_hide_it(query):
    message = '<@99> ʼapi  key=abcdefʼ'  # U+02BC hides the secret rule's word boundary.
    assert excerpt(query, message) is query and research_query(query, message) is None


@pytest.mark.parametrize('query,message,expected', [
    ('weather in denver', 'fri weather in denver', 'weather in denver'),
    ("what's the weather in denver", "fri what's the weather in denver", "what's the weather in denver"),
    ("what's new with nova@example.com", "fri what's new with nova@example.com", None),
    ('token=abcdefgh', 'fri token=abcdefgh', None),
    ('localhost status', 'fri localhost status', None),
])
def test_exact_parts_behave_as_before(query, message, expected):
    assert excerpt(query, message) is query and research_query(query, message) == expected


@pytest.mark.parametrize('text', ['apikey=abcdef', 'api key=abcdef', 'api_key:abcdef', 'api-key =abcdef'])
def test_api_key_spellings_already_refused_stay_refused(text):
    assert not public_query(text, 'fri look up '+text)


@pytest.mark.parametrize('own', ['api  key=abcdef', 'api\tkey=abcdef', 'api _-key=abcdef'])
def test_api_key_with_wider_separators_is_refused_mapped_or_exact(own):
    message = '<@99> '+own
    assert research_query('api key=abcdef', message) is None
    assert not public_query(own, message) and research_query(own, message) is None


def test_search_action_sends_the_members_own_text_not_the_models_spelling(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        agent.record = AsyncMock()
        actions = Actions(agent, 20, 1, True)
        actions.message, actions.model, actions.effort = CURLY, 'gpt-6.1-sol', 'high'
        with patch('fri.fri_actions.lookup', new=AsyncMock(return_value=(
                {'kind': 'web_search', 'sources': ['https://example.com']}, {}, 'completed'))) as search:
            assert 'web_search' in await actions.available()
            assert (await actions.execute({'kind': 'web_search', 'query': STRAIGHT}))['kind'] == 'web_search'
            search.assert_awaited_once()
            assert search.await_args.args[1] == OWN
        await fri.close()
    asyncio.run(scenario())


def test_search_action_answers_a_pending_topic_the_member_repeats_in_other_case(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        agent.record = AsyncMock()
        actions = Actions(agent, 20, 1, True)
        actions.message, actions.model, actions.effort = 'fri Weather in Denver', 'gpt-6.1-sol', 'high'
        actions.pending = {'goal': 'web', 'topic': 'Weather in Denver', 'request_text': 'fri Weather in Denver'}
        found = ({'kind': 'web_search', 'sources': ['https://example.com']}, {}, 'completed')
        with patch('fri.fri_actions.lookup', new=AsyncMock(return_value=found)) as search:
            assert 'web_search' in await actions.available()
            result = await actions.execute({'kind': 'web_search', 'query': 'weather in denver'})
            search.assert_awaited_once()
            assert search.await_args.args[1] == 'Weather in Denver'
            assert result == found[0]
        await fri.close()
    asyncio.run(scenario())


def invited(monkeypatch, tmp_path, message):
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    agent.state['web_search_enabled'] = True
    fri.api = AsyncMock(return_value={'ok': True})
    actions = Actions(agent, 20, 1, True)
    actions.message, actions.revision = message, 0
    actions.scope = {'guild_id': '123', 'channel_id': '1', 'user_id': '20', 'conversation_id': 'public:1'}
    actions.invitation = SimpleNamespace(outside=True, current=AsyncMock(return_value=True), require_current=AsyncMock())
    found = AsyncMock(return_value=({'kind': 'web_search', 'answer': 'Public facts only.',
        'sources': ['https://example.com'], 'checked_at': '2026-10-19T20:00:00+00:00'}, 'completed'))
    return fri, actions, found


def test_invited_search_sends_the_members_own_text_not_the_models_spelling(monkeypatch, tmp_path):
    async def scenario():
        fri, actions, found = invited(monkeypatch, tmp_path, CURLY)
        with patch.object(Actions, 'lookup_public', new=found):
            result = await actions.invited_web({'kind': 'web_search', 'query': STRAIGHT})
        fri.api.assert_awaited_once_with('POST', '/chat/research/start',
                                         {**actions.scope, 'revision': 0, 'input': CURLY, 'query': OWN})
        found.assert_awaited_once_with(OWN)
        assert result['query'] == OWN == actions.research['query']
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('query', [STRAIGHT, "what's the weather in boston"])
def test_invited_search_still_refuses_text_absent_from_the_current_message(monkeypatch, tmp_path, query):
    async def scenario():
        # The weather question is only in nearby or invited context; the invitation itself says something else.
        fri, actions, found = invited(monkeypatch, tmp_path, 'fri what’s up with this')
        with patch.object(Actions, 'lookup_public', new=found):
            assert 'blocked' in await actions.invited_web({'kind': 'web_search', 'query': query})
        fri.api.assert_not_awaited()
        found.assert_not_awaited()
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('status', ['completed', 'failed', 'incomplete', 'interrupted', 'invalid_output'])
def test_web_usage_delivery_is_accepted_and_idempotent(client, status):
    report = {'attempt_id': 'a'*32, 'model': 'gpt-6.1-sol', 'effort': 'high', 'status': status,
              'role': 'web_search', 'counters': {'input_tokens': 100}}
    for _ in range(2):
        assert client.post('/chat/usage/report', headers=headers('fri'), json=report).status_code == 200
    usage = client.post('/agent/usage', headers=headers('fri'), json=actor()).json()
    assert usage[0]['role'] == 'web_search' and usage[0]['attempts'] == 1


def test_web_reply_preserves_sources_and_retains_the_delivered_answer(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        calls = []
        async def api(method, path, body=None):
            calls.append((path, body))
            if path == '/agent/admit':
                return {'allowed': True}
            if path == '/chat/context':
                return {**CONTEXT, 'revision': 0}
            return {'ok': True}
        fri.api = api
        fri.chat.respond = AsyncMock(side_effect=[
            ChatResult(status='completed', action={'kind': 'web_search', 'query': 'Python release'}),
            ChatResult(status='completed', reply='heres the [current release](https://python.org/downloads/)', draft='unexpected draft')])
        receipt = {'kind': 'web_search', 'answer': 'public evidence', 'sources': ['https://python.org/downloads/'],
                   'checked_at': '2026-10-19T20:00:00+00:00'}
        with patch('fri.fri_actions.lookup', new=AsyncMock(return_value=(receipt, {'input_tokens': 20}, 'completed'))):
            result = await fri.talk(123, 1, 20, 'fri Python release?', 'public',
                event=event(user=20, channel=1, content='fri Python release?'))
        # A verified source the model linked stays as a labelled link (cite_reply's default); the draft is still dropped.
        assert '[current release](<https://python.org/downloads/>)' in result.reply and result.draft is None
        context = fri.chat.respond.await_args.args[1]
        assert {'web_search', 'web_refine'} <= set(context['actions'])
        assert context['action_result'] == {**receipt, 'outcome': 'completed'}
        await fri.record_turn(result)  # As after a successful Discord delivery.
        saved = next(body for path, body in calls if path == '/chat/turn')
        # The delivered public answer is retained for follow-ups; the raw research stays in its receipt.
        assert saved['reply'] == result.reply and 'public evidence' not in saved['reply']
        assert saved['web_receipt'] == {k: receipt[k] for k in ('query', 'answer', 'sources', 'checked_at')}
        await asyncio.gather(*fri.usage_deliveries)
        roles = [body.get('role', 'conversation') for path, body in calls if path == '/chat/usage/report']
        # Reply receipts go out off the reply's path, so after the lookup's own.
        assert sorted(roles) == ['conversation', 'conversation', 'web_search']
        assert not list((tmp_path/'usage').glob('*.json'))
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('wording', ['share a link to a random sfw image featuring hatsune miku',
    'send me the URL for Python downloads', 'where did you find that Python release, source?'])
def test_first_request_for_a_link_is_fulfilled_without_an_extra_sources_turn(monkeypatch, tmp_path, wording):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        async def api(method, path, body=None):
            if path == '/agent/admit':
                return {'allowed': True}
            if path == '/chat/context':
                return {**CONTEXT, 'revision': 0}
            return {'ok': True}
        fri.api = api
        url = 'https://safebooru.donmai.us/posts/123'
        fri.chat.respond = AsyncMock(side_effect=[
            ChatResult(status='completed', action={'kind': 'web_search', 'query': wording}),
            ChatResult(status='completed', reply=f'here’s the [artwork]({url})')])
        receipt = {'answer': 'Selected public artwork', 'sources': [url], 'checked_at': '2026-10-22T00:00:00+00:00'}
        try:
            with patch('fri.fri_actions.lookup', new=AsyncMock(return_value=(receipt, {}, 'completed'))):
                result = await fri.talk(123, 1, 20, wording, 'public', event=event(user=20, channel=1, content=wording))
            assert result.reply == f'here’s the [artwork](<{url}>)'
            assert fri.chat.respond.await_count == 2
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_native_plan_attribution_requires_the_whole_final_part():
    answer, url = 'A sourced answer.', 'https://www.python.org/downloads/'
    source = {'type': 'url_citation', 'url': url, 'start_index': 0, 'end_index': len(answer)}
    def run(part, extra=()):
        output = [{'type': 'web_search_call', 'id': 'ws', 'status': 'completed'}, {'type': 'message', 'id': 'm', 'content': [part]}]
        stream = list(extra) + [{'type': 'response.completed', 'response': {'output': output}}]
        return asyncio.run(lookup(Chat(SimpleNamespace(access_token=lambda: 'plan'), transport(stream)), 'Python', 'model', 'high'))[0]
    part = {'type': 'output_text', 'text': answer, 'annotations': [source]}
    assert run(part).attribution == (answer, url)
    assert run({**part, 'annotations': [{**source, 'end_index': 1}]}).attribution is None
    assert run({**part, 'annotations': []}, [{'type': 'response.output_text.annotation.added', 'annotation': source}]).attribution is None
    assert run({**part, 'text': answer + ' more'}).attribution is None
    assert run({**part, 'annotations': [source, source]}).attribution is None
    assert run({**part, 'text': '[A](https://example.org)', 'annotations': [source]}).attribution is None


def test_a_message_gets_three_lookups_and_the_refusal_after_them_says_so(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['web_search_enabled'] = True
        topics = ['Python release', 'lunar eclipse', 'chess final']
        actions = Actions(agent, 20, 1, True)
        actions.message = 'fri look up ' + ', '.join(topics)
        actions.event = event(user=20, channel=1, content=actions.message)
        fri.api = AsyncMock(return_value={'ok': True})
        answer = {'kind': 'web_search', 'answer': 'public evidence', 'sources': ['https://python.org/'], 'checked_at': '2026-10-19T20:00:00+00:00'}
        try:
            with patch('fri.fri_actions.lookup', new=AsyncMock(side_effect=lambda *_, **__: (dict(answer), {}, 'completed'))) as lookup:
                assert (await actions.execute({'kind': 'web_search', 'query': topics[0]}))['query'] == topics[0]
                assert (await actions.execute({'kind': 'web_search', 'query': topics[1]}))['query'] == topics[1]
                assert (await actions.execute({'kind': 'web_refine', 'query': ''}))['query'] == topics[1]  # The latest topic.
                for action in ({'kind': 'web_search', 'query': topics[2]}, {'kind': 'web_refine', 'query': ''}):
                    assert 'Three lookups per message' in (await actions.execute(action))['blocked']
                assert lookup.await_count == 3
        finally:
            await fri.close()
    asyncio.run(scenario())
