import asyncio
import copy
import datetime as dt
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import CONTEXT, event
from compat_tests.test_fri_agent import setup_agent as setup_agent
from compat_tests.test_fri_chat import call_event
from fri.fri_actions import Actions
from fri.fri_chat import Chat, ChatResult
from fri.fri_history_search import MAX_DAYS, bounds, valid_action
from fri.fri_runner import run
from fri.state.fri_agent_store import snowflake_floor


def query(**changes):
    return {'kind': 'history_search', 'channel_id': '1', 'query': 'played', 'author': '',
            'after': '', 'before': '', 'has': '', 'cursor': '', **changes}


def setup(monkeypatch, tmp_path, *, public=True, text="fri find kev's meme from yesterday"):
    fri, agent, channels, _ = harness(monkeypatch, tmp_path)
    actions = Actions(agent, 20, 1 if public else 999, public)
    actions.event = event(user=20, channel=actions.channel, guild=123 if public else None, content=text)
    actions.event.id = int(snowflake_floor(time.time()-2))
    actions.event.created_at = dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=2)
    actions.event.webhook_id, actions.event.mentions = None, []
    actions.message = text
    source = actions.event
    rows, messages = [], {}
    for index in range(12):
        at = time.time()-(index+1)*86400
        mid = snowflake_floor(at)
        row = {'id': mid, 'channel_id': '1', 'content': f'played game {index}',
               'author': {'id': '30', 'bot': False}, 'hit': True}
        rows.append(row)
        messages[int(mid)] = SimpleNamespace(id=int(mid), author=SimpleNamespace(
            id=30, bot=False, display_name='Dipper'), content=row['content'], webhook_id=None,
            created_at=dt.datetime.fromtimestamp(at, dt.timezone.utc),
            jump_url='https://discord.com/channels/123/1/'+mid)
    async def fetch(mid):
        return source if mid == source.id else messages[mid]
    for channel in channels.values():
        channel.guild.me = SimpleNamespace(id=99)
        channel.fetch_message = AsyncMock(side_effect=fetch)
    source.channel = channels[1] if public else SimpleNamespace(id=999, fetch_message=AsyncMock(return_value=source))
    async def http(route, *, params):
        if route.path.endswith('/members/search'):
            return [{'nick': 'Dipper', 'user': {'id': '30', 'username': 'dipper', 'bot': False}}]
        return {'messages': [[row] for row in rows if int(params['min_id']) <= int(row['id']) < int(params['max_id'])][:params['limit']]}
    fri.http.request = AsyncMock(side_effect=http)
    fri.api = AsyncMock(return_value={'actions': []})
    return fri, agent, actions, channels, rows, messages


def test_date_limits_and_action_fields_are_bounded():
    assert valid_action(query())
    assert not valid_action(query(cursor='invented'))
    assert not valid_action(query(query='x'*81))
    now = time.time()
    assert bounds('', '', now) == (now-MAX_DAYS*86400, now)
    with pytest.raises(ValueError):
        bounds('2026-99-99', '', now)
    with pytest.raises(ValueError):
        bounds('2026-02-01', '2026-01-01', now)


def test_two_pages_keep_scoped_filters_without_skipping_unshown_hits(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, _, rows, _ = setup(monkeypatch, tmp_path)
        first = await actions.execute(query())
        assert [r['id'] for r in first['messages']] == [r['id'] for r in rows[:5]]
        assert first['remaining_searches'] == 1 and first['complete_archive'] is False
        second = await actions.execute(query(cursor=first['next_cursor']))
        assert [r['id'] for r in second['messages']] == [r['id'] for r in rows[5:10]]
        assert not second['next_cursor'] and second['remaining_searches'] == 0
        assert 'blocked' in await actions.execute(query(query='watched'))
        calls = fri.http.request.call_args_list
        assert len(calls) == 2 and calls[0].kwargs['params']['channel_id'] == '1'
        assert calls[1].kwargs['params']['max_id'] == rows[4]['id']
        assert actions.private_evidence and await actions.valid()
        for kind in ('gene_command', 'work_save', 'prepare_post', 'schedule_task', 'plan_prepare'):
            assert 'blocked' in await actions.execute({'kind': kind})
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['member_optout', 'changed', 'requester_permission', 'bot_permission'])
def test_retrieved_evidence_is_revalidated_before_answer(monkeypatch, tmp_path, change):
    async def scenario():
        fri, agent, actions, channels, _, messages = setup(monkeypatch, tmp_path)
        result = await actions.execute(query())
        assert len(result['messages']) == 5
        if change == 'member_optout':
            agent.profile.return_value = {'enabled': False, 'revision': 1}
        elif change == 'changed':
            messages[int(result['messages'][0]['id'])].content = 'edited while the model was answering'
        else:
            channels[1].permissions_for = lambda member: SimpleNamespace(
                view_channel=False if change == 'requester_permission' else member.id != 99,
                read_message_history=True)
        assert not await actions.valid()
        await fri.close()
    asyncio.run(scenario())


def test_public_cannot_search_another_channel_but_verified_dm_can(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, _, _, _ = setup(monkeypatch, tmp_path)
        assert 'blocked' in await actions.execute(query(channel_id='2'))
        fri.http.request.assert_not_awaited()
        await fri.close()
        fri, _, actions, _, _, _ = setup(monkeypatch, tmp_path, public=False)
        assert 'blocked' in await actions.execute(query(channel_id='999'))
        fri.http.request.assert_not_awaited()
        assert 'messages' in await actions.execute(query(channel_id='1'))
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('invalid', ['channel', 'author', 'date', 'oversize', 'duplicate', 'indexing'])
def test_untrusted_search_responses_cannot_expand_scope(monkeypatch, tmp_path, invalid):
    async def scenario():
        fri, _, actions, _, rows, _ = setup(monkeypatch, tmp_path)
        data = copy.deepcopy(rows[:3])
        action = query()
        if invalid == 'channel':
            data[0]['channel_id'] = '2'
        elif invalid == 'author':
            action['author'] = '<@30>'
            actions.message = actions.event.content = 'find old messages from <@30>'
            data[0]['author']['id'] = '40'
        elif invalid == 'date':
            data[0]['id'] = snowflake_floor(time.time()-400*86400)
        elif invalid == 'oversize':
            data = rows
        elif invalid == 'duplicate':
            data.append(data[0])
        response = {'messages': [[row] for row in data]}
        if invalid == 'indexing':
            response = {'code': 110000, 'retry_after': 1}
        fri.http.request = AsyncMock(return_value=response)
        result = await actions.execute(action)
        assert 'error' in result and not result.get('messages')
        await fri.close()
    asyncio.run(scenario())


def test_member_name_resolution_is_explicit_and_bot_optout_messages_are_skipped(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, actions, _, rows, _ = setup(monkeypatch, tmp_path,
            text='what game did Dipper recommend last week?')
        result = await actions.execute(query(author='Dipper'))
        assert result['author_id'] == '30'
        assert fri.http.request.call_args.kwargs['params']['author_id'] == '30'
        await fri.close()
        fri, agent, actions, _, rows, _ = setup(monkeypatch, tmp_path)
        rows[0]['author']['bot'] = True
        rows[1]['webhook_id'] = '123'
        agent.profile.return_value = {'enabled': False, 'revision': 1}
        assert (await actions.execute(query()))['messages'] == []
        await fri.close()
    asyncio.run(scenario())


def test_search_cursor_is_tied_to_exact_filters_and_lifetime(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, _, _, _ = setup(monkeypatch, tmp_path)
        first = await actions.execute(query())
        assert 'blocked' in await actions.execute(query(query='watched', cursor=first['next_cursor']))
        actions.history.pages = 0
        assert 'blocked' in await actions.execute(query(cursor=first['next_cursor']))
        await fri.close()
    asyncio.run(scenario())


def test_history_action_schema_and_runner_keep_one_refinement_and_remove_persistence(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, _, _, _ = setup(monkeypatch, tmp_path)
        offered = await actions.available()
        assert 'history_search' in offered
        assert 'plan_prepare' in offered
        persistent = {'work_save', 'prepare_post', 'clarify', 'schedule_task', 'plan_prepare'}
        context = {**CONTEXT, 'actions': {**offered, **dict.fromkeys(persistent, {})}}
        calls = []
        async def chat(text, ctx):
            calls.append(ctx)
            assert not persistent & set(ctx['actions'])
            if len(calls) == 1:
                assert 'history_search' in ctx['actions']
                return ChatResult(status='completed', action=query(cursor=ctx['action_result']['next_cursor']))
            assert 'history_search' not in ctx['actions']
            return ChatResult(status='completed', reply='Dipper mentioned game 8.')
        fri.chat_once = chat
        result, receipts, _ = await run(fri, actions, actions.message, context, ChatResult(action=query()))
        assert result.reply and len(receipts) == 2 and await actions.valid()
        call = query()
        model = Chat(SimpleNamespace(access_token=lambda: 'test'), httpx.MockTransport(lambda request: httpx.Response(200,
            text='data: '+json.dumps(call_event('history_search', {k: v for k, v in call.items() if k != 'kind'}))+'\n\n')))
        parsed = await model.respond(actions.message, {**CONTEXT, 'actions': offered})
        assert parsed.status == 'completed' and parsed.action == call
        await fri.close()
    asyncio.run(scenario())


def test_search_after_disable_and_reenable_excludes_pre_removal_posts(monkeypatch, tmp_path, setup_agent):
    from fri.state.fri_agent_store import AgentStore
    from fri.state.store import Store

    async def scenario():
        store, settings, _ = setup_agent
        fri, agent, actions, _, rows, messages = setup(monkeypatch, tmp_path,
            text='what did Dipper say yesterday?')  # Main admits this too.
        cutoff = time.time()-20
        old_id = rows[0]['id']
        at = time.time()-5
        rows[0]['id'] = snowflake_floor(at)
        recent = messages.pop(int(old_id))
        recent.id = int(rows[0]['id'])
        recent.created_at = dt.datetime.fromtimestamp(at, dt.timezone.utc)
        recent.jump_url = 'https://discord.com/channels/123/1/'+rows[0]['id']
        messages[recent.id] = recent
        store.personal_control('30', 'disable', discord_at=cutoff)
        store.personal_control('30', 'enable')
        # Reopen durable state, rather than keeping a synthetic enabled flag.
        controller = AgentStore(Store(settings.db), settings)
        profile = controller.context('1', '30', '123')
        assert profile['enabled'] and profile['removed_at_discord'] == cutoff
        agent.profile = AsyncMock(return_value=profile)
        try:
            result = await actions.execute(query())
            assert [row['id'] for row in result['messages']] == [rows[0]['id']]
            assert set(actions.history.evidence) == {('1', int(rows[0]['id']))}
        finally:
            await fri.close()
    asyncio.run(scenario())


def dm_setup(monkeypatch, tmp_path, *, keep_channels=False):
    from unittest.mock import Mock

    import discord

    fri, agent, actions, _, _, _ = setup(monkeypatch, tmp_path, public=False, text='search our dm for played')
    monkeypatch.setenv('FRI_DM_HISTORY_SEARCH', '1')
    agent.config['support_dms'], agent.member.return_value, fri._connection.user = True, SimpleNamespace(id=20), SimpleNamespace(id=99)
    peer = SimpleNamespace(id=20, bot=False, display_name='member')
    channel = discord.DMChannel(me=fri.user, state=SimpleNamespace(store_user=lambda _: peer),
                                data={'id': '999', 'recipients': [{}]})
    fri.fetch_channel = AsyncMock(return_value=copy.copy(channel))
    channel.recipients = []
    actions.event.channel, actions.event.author = channel, peer
    actions.event.edited_at, actions.event.attachments, actions.event.guild = None, [], None
    rows, calls = [], []
    for n in range(110):
        at = dt.datetime.now(dt.timezone.utc)-dt.timedelta(minutes=n+1)
        row = Mock(spec=discord.Message, id=int(snowflake_floor(at.timestamp())), channel=channel, guild=None,
                   author=peer, webhook_id=None, content=f'played {n}', created_at=at, edited_at=None, attachments=[])
        rows.append(row)
    fetched = {row.id: row for row in [actions.event, *rows]}
    async def fetch(self, mid):
        return fetched[mid]
    async def history(self, **kwargs):
        calls.append(kwargs)
        for row in rows:
            yield row
    monkeypatch.setattr(discord.DMChannel, 'fetch_message', fetch)
    monkeypatch.setattr(discord.DMChannel, 'history', history)
    if not keep_channels:
        fri.get_channel = lambda _: None
    return fri, agent, actions, rows, fetched, calls


def test_a_dm_with_no_server_channels_offers_and_runs_one_own_dm_search(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, rows, _, calls = dm_setup(monkeypatch, tmp_path)
        try:
            offer = await actions.available()
            assert set(offer) == {'history_search'} and offer['history_search']['channels'] == []
            result = await actions.execute(query(channel_id=''))
            assert result['shown'] and not result['channel_id'] and len(calls) == 1
            assert 'one search only' in (await actions.execute(query(channel_id='')))['blocked']
            assert 'one search only' in (await actions.execute({'kind': 'web_search', 'query': 'x'}))['blocked']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_the_dm_history_switch_leaves_a_dms_other_tools_alone(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        agent.state['web_search_enabled'] = True
        actions.web_search = AsyncMock(return_value={'kind': 'web_search', 'answer': 'sunny'})
        try:
            offer = await actions.available()
            assert {'history_search', 'web_search'} <= set(offer) and offer['history_search']['channels']
            assert 'sunny' in str(await actions.execute({'kind': 'web_search', 'query': 'weather in tokyo'}))
            assert 'blocked' not in await actions.execute({'kind': 'web_search', 'query': 'weather in tokyo'})
        finally:
            await fri.close()
        # On a fresh turn the own-DM search is the only step, and the runner offers nothing after it.
        fri, _, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        try:
            offered = await actions.available()
            seen = []
            async def chat(text, ctx):
                seen.append(ctx['actions'])
                return ChatResult(status='completed', reply='found it')
            fri.chat_once = chat
            context = {**CONTEXT, 'actions': offered}
            result, receipts, _ = await run(fri, actions, actions.message, context, ChatResult(action=query(channel_id='')))
            assert result.reply and len(receipts) == 1 and seen == [{}]
            assert 'one search only' in (await actions.execute({'kind': 'web_search', 'query': 'x'}))['blocked']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_an_own_dm_search_after_a_server_search_or_other_step_is_blocked_and_holds_nothing(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        try:
            assert 'messages' in await actions.execute(query(channel_id='1'))
            fri.get_channel = lambda _: None  # Access revoked after the server read.
            agent.profile.return_value = {'enabled': False, 'revision': 1}  # And the author opted out.
            assert 'fresh message' in (await actions.execute(query(channel_id='')))['blocked']
            assert actions.history.dm_request is None and not await actions.valid()
        finally:
            await fri.close()
        fri, agent, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        actions.web_search = AsyncMock(return_value={'kind': 'web_search', 'answer': 'sunny'})
        agent.state['web_search_enabled'] = True
        try:
            await actions.execute({'kind': 'web_search', 'query': 'weather in tokyo'})
            assert 'fresh message' in (await actions.execute(query(channel_id='')))['blocked']
            assert actions.history.dm_request is None
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_refused_own_dm_search_never_holds_the_turn(monkeypatch, tmp_path):
    async def scenario():
        fri, _, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        try:
            assert 'unavailable' in (await actions.execute(query(channel_id='', author='Dipper')))['blocked']
            actions.history.dm_bound = AsyncMock(return_value=False)
            assert 'changed or is unavailable' in (await actions.execute(query(channel_id='')))['blocked']
            assert actions.history.dm_request is None and actions.history.pages == 0 and await actions.valid()
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_held_dm_request_never_skips_the_server_evidence_checks(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, actions, _, _, _ = dm_setup(monkeypatch, tmp_path, keep_channels=True)
        try:
            assert 'messages' in await actions.execute(query(channel_id=''))
            assert await actions.valid()
            actions.sources = {'1'}
            fri.get_channel = lambda _: None  # The server source is no longer readable.
            assert not await actions.valid()
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_the_runner_reoffers_the_server_search_without_the_dm_text(monkeypatch, tmp_path):
    async def scenario():
        from fri.agent.tools.text import HISTORY_SEARCH_DM
        fri, _, actions, _, _, _ = setup(monkeypatch, tmp_path)
        offered = await actions.available()
        offered['history_search']['description'] += HISTORY_SEARCH_DM
        seen = []
        async def chat(text, ctx):
            seen.append(ctx['actions'])
            return ChatResult(status='completed', reply='ok')
        fri.chat_once = chat
        await run(fri, actions, actions.message, {**CONTEXT, 'actions': offered}, ChatResult(action=query()))
        assert seen and HISTORY_SEARCH_DM not in seen[0]['history_search']['description']
        await fri.close()
    asyncio.run(scenario())
