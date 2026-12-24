import asyncio
import copy
import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest
from compat_tests.red import red, runtime

from fri.state.control_store import Controls
from fri.state.fri_pending import research_query
from fri.state.fri_research import start as start_research
from fri.state.store import Store
from state.test_api import headers
from state.test_fri_research import RECEIPT
from state.test_gene_controls import control_body, controls_api  # noqa: F401


def origin(goal='play', text='can you join the VC and play music', **scope):
    body = control_body(**scope)
    body['source'] = {**body['source'], 'id': str(discord.utils.time_snowflake(
        dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=60)))}
    return {**body, 'request_text': text, 'goal': goal}


def arm(store, body=None, topic=''):
    body = body or origin()
    question = {'goal': body['goal'], 'question': 'what song do you want?' if body['goal'] == 'play' else 'which one?', 'topic': topic}
    store.save_chat(body['guild_id'], body['conversation_id'], body['user_id'], body['revision'],
        body['request_text'], question['question'], 'model', 'high', source=body['source'], clarification=question)
    return store.chat_context(body['guild_id'], body['conversation_id'], body['user_id'])['pending']


def answer(pending, **changes):
    return control_body(request_text='blind melon no rain', argument='blind melon no rain',
                        continuation_id=pending['source']['id'], **changes)


def test_pending_request_survives_restart_and_only_one_answer_can_enqueue(store):
    pending = arm(store)
    restarted = Store(store.path)
    assert restarted.chat_context('123', 'public:1', '20')['pending'] == pending
    controls = Controls(restarted)
    body = answer(pending)
    identifier = controls.enqueue(body)['id']
    assert controls.enqueue(body)['id'] == identifier  # delivery retry is not another command
    assert restarted.chat_context('123', 'public:1', '20')['pending'] is None
    next_answer = copy.deepcopy(body)
    next_answer['source']['id'] = str(int(body['source']['id'])+1)
    with pytest.raises(ValueError):
        controls.enqueue(next_answer)
    claim = controls.poll(['play'])
    # Only member-authored authorization fields travel with the command, never the question.
    assert claim['continuation'] == {k: pending[k] for k in ('goal', 'source', 'request_text', 'revision')}
    assert claim['argument'] == 'blind melon no rain'
    assert controls.poll(['play']) is None
    with pytest.raises(ValueError):
        arm(restarted, {**origin(), 'source': pending['source']})


@pytest.mark.parametrize('erased', [False, True])
def test_consumed_origin_cannot_replay_as_a_direct_command_even_after_erasure(store, erased):
    initial = origin()
    pending = arm(store, initial)
    controls = Controls(store)
    body = answer(pending)
    identifier = controls.enqueue(body)['id']
    claim = controls.poll(['play'])
    controls.start(identifier, claim['lease'])
    controls.finish(identifier, claim['lease'], {'output': 'Track enqueued'})
    if erased:
        store.personal_control('20', 'disable')
    restarted = Store(store.path)
    revision = restarted.chat_context('123', 'public:1', '20')['revision']
    replay = {key: value for key, value in initial.items() if key != 'goal'}
    replay['revision'] = revision
    with patch('time.time', return_value=time.time()+4):
        with pytest.raises(ValueError, match='already handled'):
            Controls(restarted).enqueue(replay)
        with pytest.raises(ValueError):
            arm(restarted, {**initial, 'revision': revision})
    assert Controls(restarted).poll(['play']) is None
    with restarted.connection() as db:
        assert db.execute('SELECT count(*) FROM gene_controls').fetchone()[0] == 1


def test_cancellation_requires_fresh_scoped_event_and_allows_a_new_request(controls_api):  # noqa: F811
    client, controls = controls_api
    pending = arm(controls.store)
    body = {key: control_body()[key] for key in ('guild_id', 'user_id', 'channel_id', 'conversation_id', 'source')}
    body['input'] = 'never mind'
    path = '/chat/pending/cancel'
    for role in ('runtime', 'worker', 'deploy'):
        assert client.post(path, headers=headers(role), json=body).status_code == 401
    for changed in (
        {**body, 'input': 'no rain'},
        {**body, 'source': {**body['source'], 'user_id': '30'}},
        {**body, 'source': {**body['source'], 'kind': 'discord_interaction'}},
        {**body, 'source': {**body['source'], 'id': str(discord.utils.time_snowflake(
            dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=301)))}},
    ):
        assert client.post(path, headers=headers('fri'), json=changed).status_code == 400
    older = {**body, 'source': {**body['source'], 'id': str(int(pending['source']['id'])-1)}}
    other = {**body, 'user_id': '30', 'source': {**body['source'], 'user_id': '30'}}
    elsewhere = {**body, 'channel_id': '2', 'conversation_id': 'public:2',
                 'source': {**body['source'], 'channel_id': '2'}}
    for changed in (older, other, elsewhere):
        assert client.post(path, headers=headers('fri'), json=changed).json() == {'cancelled': False}
    assert controls.store.chat_context('123', 'public:1', '20')['pending'] == pending
    assert client.post(path, headers=headers('fri'), json=body).json() == {'cancelled': True}
    assert client.post(path, headers=headers('fri'), json=body).json() == {'cancelled': False}
    new = origin()
    new['source']['id'] = str(int(body['source']['id'])+1)
    assert arm(controls.store, new)['source']['id'] == new['source']['id']


@pytest.mark.parametrize('change', ['user', 'channel', 'guild', 'private', 'expired', 'clear', 'disable',
                                   'cancel', 'different_action', 'argument', 'same_message', 'unrelated_turn'])
def test_continuations_cannot_cross_scope_expiry_privacy_or_action(store, change):
    pending = arm(store)
    body = answer(pending)
    if change in ('user', 'channel', 'guild'):
        key = change+'_id'
        body[key] = body['source'][key] = '999'
        if change == 'channel':
            body['conversation_id'] = 'public:999'
    elif change == 'private':
        body['source']['guild_id'] = None
        body['conversation_id'] = 'private:1'
    elif change == 'expired':
        with store.connection() as db:
            db.execute('UPDATE chat_pending SET created=?', (time.time()-301,))
    elif change == 'clear':
        store.clear_chats('20')
    elif change == 'disable':
        store.personal_control('20', 'disable')
    elif change == 'cancel':
        body['request_text'] = body['argument'] = 'nah nevermind'
    elif change == 'different_action':
        body['action'], body['argument'] = 'stop', ''
    elif change == 'argument':
        body['argument'] = 'a different song from someone else'
    elif change == 'same_message':
        body['source']['id'] = pending['source']['id']
    elif change == 'unrelated_turn':
        store.save_chat('123', 'public:1', '20', 0, 'anyway how was your day', 'fine', 'model', 'high', source=body['source'])
    with pytest.raises(ValueError):
        Controls(store).enqueue(body)
    assert Controls(store).poll(['play']) is None


def test_public_research_confirmation_preserves_question_not_private_context(store):
    pending = arm(store, origin(goal='web', text='fri how are the bills doing nowadays'),
                  topic='how are the bills doing nowadays')
    assert research_query(pending['topic'], 'ya', pending) == pending['topic']
    assert research_query('private saved detail', 'ya', pending) is None
    assert research_query(pending['topic'], 'never mind', pending) is None
    receipt = {**RECEIPT, 'query': pending['topic']}
    source = control_body()['source']
    start_research(store, '123', 'public:1', '20', 0, source, 'ya', pending['topic'])
    store.save_chat('123', 'public:1', '20', 0, 'ya', 'Earlier check: web_search', 'model', 'high',
                    source=source, web_receipt=receipt)
    assert store.chat_context('123', 'public:1', '20')['web_research'] == [receipt]
    assert store.chat_context('123', 'public:1', '20')['pending'] is None


def test_research_start_accepts_the_members_own_text_fri_maps_the_query_to(store):
    text, model = 'fri What’s the weather  in Denver', "what's the weather in denver"
    said = research_query(model, text)
    assert said == 'What’s the weather  in Denver' and said in text
    source = control_body()['source']
    with pytest.raises(ValueError):  # The model's own spelling is never what leaves.
        start_research(store, '123', 'public:1', '20', 0, source, text, model)
    assert start_research(store, '123', 'public:1', '20', 0, source, text, said) == {'ok': True}
    with store.connection() as db:
        assert [r[0] for r in db.execute('SELECT query FROM web_requests')] == [said]


def test_pending_clarification_carries_the_members_own_text_and_the_controller_accepts_it(store):
    pending = arm(store, origin(goal='web', text='fri how are the bills doing nowadays'),
                  topic='how are the bills doing nowadays')
    text = 'ya the Bills’  defense'
    query = research_query("the bills' defense", text, pending)
    assert query == pending['topic']+'; clarification: the Bills’  defense'
    assert query.split('; clarification: ', 1)[1] in text
    assert research_query(pending['topic'], text, pending) == pending['topic']
    # The pending question in another case is saved history, not the current message.
    assert research_query('How Are The Bills Doing Nowadays', 'ya', pending) is None
    start_research(store, '123', 'public:1', '20', 0, control_body()['source'], text, query)
    with store.connection() as db:
        assert [r[0] for r in db.execute('SELECT query FROM web_requests')] == [query]


def test_pending_topic_repeated_in_other_case_is_the_topic_on_both_sides(store):
    pending = arm(store, origin(goal='web', text='fri Weather in Denver'), topic='Weather in Denver')
    query = research_query('weather in denver', 'fri Weather in Denver', pending)
    assert query == 'Weather in Denver'
    start_research(store, '123', 'public:1', '20', 0, control_body()['source'], 'fri Weather in Denver', query)
    with store.connection() as db:
        assert [r[0] for r in db.execute('SELECT query FROM web_requests')] == [query]


@red
@pytest.mark.parametrize('tamper', ['edited', 'author', 'no_voice'])
def test_runtime_rechecks_original_request_and_member_permissions(store, tamper):
    async def scenario():
        pending = arm(store)
        body = answer(pending)
        controls = Controls(store)
        controls.enqueue(body)
        claim = controls.poll(['play'])
        bot, runner, cog, _, member, channel, calls, message = await runtime()
        message.id, message.content = int(body['source']['id']), body['request_text']
        original = copy.copy(message)
        original.id, original.content = int(pending['source']['id']), pending['request_text']
        if tamper == 'edited':
            original.content = 'never mind'
        if tamper == 'author':
            original.author = SimpleNamespace(id=30)
        member.voice = None if tamper == 'no_voice' else SimpleNamespace(channel=SimpleNamespace(id=8))
        channel.fetch_message = AsyncMock(side_effect=lambda mid: original if mid == original.id else message)
        try:
            assert 'blocked' in await runner.execute(cog, claim)
            assert not calls
        finally:
            await runner.close()
            await bot.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['user', 'channel', 'source', 'query', 'expired', 'privacy'])
def test_research_receipt_permit_is_scoped_bounded_and_cannot_authorize_commands(store, change):
    pending = arm(store, origin(goal='web', text='how are the bills doing nowadays'), topic='how are the bills doing nowadays')
    source = control_body()['source']
    start_research(store, '123', 'public:1', '20', 0, source, 'ya', pending['topic'])
    with pytest.raises(ValueError):
        Controls(store).enqueue(answer(pending))  # Web evidence is never music authority.
    user, channel, query = '20', 'public:1', pending['topic']
    if change == 'user':
        user = source['user_id'] = '30'
    elif change == 'channel':
        channel, source['channel_id'] = 'public:2', '2'
    elif change == 'source':
        source['id'] = str(int(source['id'])+1)
    elif change == 'query':
        query = 'a private fact absent from the request'
    elif change == 'expired':
        with store.connection() as db:
            db.execute('UPDATE web_requests SET created=?', (time.time()-601,))
    else:
        store.personal_control('20', 'disable')
    with pytest.raises(ValueError):
        store.save_chat('123', channel, user, 0, 'ya', 'checked', 'model', 'high', source=source,
                        web_receipt={**RECEIPT, 'query': query})


def test_only_fri_can_start_a_pending_public_lookup(controls_api):  # noqa: F811
    client, controls = controls_api
    pending = arm(controls.store, origin(goal='web', text='how are the bills doing nowadays'), topic='how are the bills doing nowadays')
    source = control_body()['source']
    body = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1',
            'source': source, 'revision': 0, 'input': 'ya', 'query': pending['topic']}
    for role in ('worker', 'runtime', 'deploy'):
        assert client.post('/chat/research/start', headers=headers(role), json=body).status_code == 401
    assert client.post('/chat/research/start', headers=headers('fri'), json=body).status_code == 200
    assert client.post('/chat/research/start', headers=headers('fri'), json={**body, 'query': 'private saved notes'}).status_code == 400


def split(store):
    """A request sent in two messages: "fri play", then the song."""
    body = control_body(request_text='blind melon no rain', argument='blind melon no rain')
    first = {**body['source'], 'id': str(int(body['source']['id'])-(1000 << 22))}
    return {**body, 'burst_origin': {'source': first, 'text': 'fri play'}, 'continuation_id': first['id']}


@pytest.mark.parametrize('answered_first', [True, False])
@pytest.mark.parametrize('kind', [lambda store: answer(arm(store)), split], ids=['answer', 'split'])
def test_an_answer_or_a_split_request_carries_one_command(store, kind, answered_first):
    controls = Controls(store)
    body = {**kind(store), 'turn': 'a'*32}
    other = {**{key: value for key, value in body.items() if key not in ('continuation_id', 'burst_origin')}, 'action': 'skip', 'argument': ''}
    first, second = (body, other) if answered_first else (other, body)
    queued = controls.enqueue(first)['id']
    with pytest.raises(ValueError, match='already handled'):
        controls.enqueue(second)
    assert controls.enqueue(first)['id'] == queued  # The same command again is still its own.
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM gene_controls').fetchone()[0] == 1


def test_a_reminder_can_follow_an_answer(controls_api):  # noqa: F811
    client, controls = controls_api
    body = {**answer(arm(controls.store)), 'turn': 'a'*32}
    controls.enqueue(body)
    scope = {key: body[key] for key in ('guild_id', 'user_id', 'channel_id', 'conversation_id', 'source', 'revision')}
    reminded = client.post('/social/tasks/schedule', headers=headers('fri'), json={
        **scope, 'kind': 'remind', 'body': 'no rain', 'timezone': 'UTC', 'request_text': 'blind melon no rain',
        'local_time': (dt.datetime.now(dt.timezone.utc)+dt.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')})
    assert reminded.is_success and reminded.json()['state'] == 'scheduled'
